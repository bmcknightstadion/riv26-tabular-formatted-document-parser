import boto3 
import botocore 
from pypdf import PdfReader, PdfWriter
import pdf2image 
import time 
import json
import urllib.parse
import logging 
import base64 
import os 
import io
import shutil
import tempfile
from botocore.config import Config

logger = logging.getLogger()
logger.setLevel(logging.INFO)

DYNAMOTABLE= os.getenv('DYNAMO_TABLE_NAME')

BOTO_CONFIG = Config(retries={'max_attempts': 5, 'mode': 'adaptive'})
# Textract analyze_document rejects inline documents larger than 10 MB.
TEXTRACT_MAX_BYTES = 10 * 1024 * 1024
# Stop starting new work when this little time is left, so the status can still be written.
MIN_REMAINING_MS = 20000


class UserError(Exception):
    """Failure with a message that is safe to show to the user."""


def check_time(context):
    if context is not None and context.get_remaining_time_in_millis() < MIN_REMAINING_MS:
        raise UserError('Processing timed out. Try fewer pages or a smaller file')


def safe_segment(value, name):
    """Reject values that could escape their S3 prefix."""
    if (not isinstance(value, str) or not value or value in ('.', '..')
            or '/' in value or '\\' in value or '\x00' in value):
        raise UserError(f'Invalid {name}')
    return value

def parse_page_spec(pages, total):
    """Return a list of 0-based page indexes. Raises UserError on bad input."""
    if not pages or pages[0] == '':
        return list(range(total))
    result = []
    for spec in pages:
        try:
            if '-' in spec:
                start, end = (int(x) for x in spec.split('-'))
            else:
                start = end = int(spec)
        except (ValueError, TypeError):
            raise UserError('Invalid page selection')
        if start < 1 or end < start or end > total:
            raise UserError('Page out of range')
        result.extend(range(start - 1, end))
    return result

def get_pages(pdf_path, pages, output_path):
    logger.info(f'Getting Pages {pages}')
    pdf_reader = PdfReader(pdf_path)
    if pdf_reader.is_encrypted:
        raise UserError('PDF is password protected')
    pdf_writer = PdfWriter()
    for page in parse_page_spec(pages, len(pdf_reader.pages)):
        write_page(pdf_reader, pdf_writer, page)
    with open(output_path, 'wb') as out: 
        pdf_writer.write(out)

def write_page(reader, writer, page):
    writer.add_page(reader.pages[page])
    logger.info(f'Appending Page#{page}')

def convert_to_imgs(pdf_path, folder_path):
    logger.info("Converting PDF to Images")
    with open(pdf_path, 'rb') as f: 
        content = f.read()
    file_names = pdf2image.convert_from_bytes(content, dpi=500, output_folder=folder_path, fmt='JPEG', paths_only=True)
    logger.info(f'Created {len(file_names)} images')
    return file_names 

def shrink_image(data):
    """Re-encode an image until it fits in Textract's inline size limit."""
    from PIL import Image
    img = Image.open(io.BytesIO(data)).convert('RGB')
    scale = 1.0
    for _ in range(6):
        scale *= 0.75
        resized = img.resize((max(1, int(img.width * scale)), max(1, int(img.height * scale))))
        buf = io.BytesIO()
        resized.save(buf, format='JPEG', quality=85)
        if buf.tell() <= TEXTRACT_MAX_BYTES:
            return buf.getvalue()
    raise UserError('Image is too large to process')

def textract_img(path_arr, context=None):
    textract = boto3.client('textract', config=BOTO_CONFIG)
    result = []
    for number, path in enumerate(path_arr, start=1):
        check_time(context)
        logger.info(f'Reading page {number} of {len(path_arr)}')
        with open(path, "rb") as img_file:
            data = img_file.read()
        if len(data) > TEXTRACT_MAX_BYTES:
            data = shrink_image(data)
        try:
            response = textract.analyze_document(
                Document={'Bytes': data},
                FeatureTypes=["TABLES"]
            )
        except botocore.exceptions.ClientError as e:
            code = e.response.get('Error', {}).get('Code', '')
            if code in ('UnsupportedDocumentException', 'BadDocumentException', 'InvalidParameterException'):
                raise UserError(f'Page {number} is not a readable document')
            raise
        result.append(response)
    logger.info("Finished Textract")
    return result 

def insert_into_s3(obj, bucket, objname): 
    s3_client = boto3.client('s3', config=BOTO_CONFIG)
    s3_client.put_object(Body=obj, Bucket=bucket, Key=objname)
    logger.info(f'Inserted {objname} to S3 bucket {bucket}')

def get_s3_object(bucket, key, filename):
    s3_client = boto3.client('s3', config=BOTO_CONFIG)
    with open(filename, 'wb') as f:
        s3_client.download_fileobj(bucket, key, f)

def get_json_s3(bucket, key):
    s3 = boto3.resource('s3', config=BOTO_CONFIG)
    content_object = s3.Object(bucket, key)
    file_content = content_object.get()['Body'].read().decode('utf-8')
    return json.loads(file_content)

def get_rows_columns_map(table_result, blocks_map, confidence):
    rows = {}
    for relationship in table_result['Relationships']:
        if relationship['Type'] == 'CHILD':
            for child_id in relationship['Ids']:
                cell = blocks_map[child_id]
                if cell['BlockType'] == 'CELL':
                    row_index = cell['RowIndex']
                    col_index = cell['ColumnIndex']
                    if row_index not in rows:
                        # create new row
                        rows[row_index] = {}
                        
                    # get the text value
                    rows[row_index][col_index] = get_text(cell, blocks_map, confidence)
    return rows


def get_text(result, blocks_map, confidence):
    """
    Add confidence + remove comma 
    """
    text = ''
    if 'Relationships' in result:
        for relationship in result['Relationships']:
            if relationship['Type'] == 'CHILD':
                for child_id in relationship['Ids']:
                    word = blocks_map[child_id]
                    if word['BlockType'] == 'WORD' and word['Confidence'] >= confidence:
                        text += word['Text'] + ' '
                    if word['BlockType'] == 'SELECTION_ELEMENT':
                        if word['SelectionStatus'] =='SELECTED':
                            text +=  'X '    
    return text

def get_table_csv_results(response, confidence):
    # Get the text blocks
    blocks = []
    for page in response: 
        blocks.append(page['Blocks'])
    blocks_map = {}
    table_blocks = []

    for block_list in blocks:
        # print(type(block_list))
        for block in block_list:
            # print(type(block))
            # print(f'Block is {block}')
            blocks_map[block['Id']] = block
            if block['BlockType'] == "TABLE":
                table_blocks.append(block)

    if len(table_blocks) <= 0:
        raise UserError('No tables found in the document')

    csv = ''
    for index, table in enumerate(table_blocks):
        csv += generate_table_csv(table, blocks_map, index, confidence)
        csv += '\n\n'

    return csv

def generate_table_csv(table_result, blocks_map, table_index, confidence):
    rows = get_rows_columns_map(table_result, blocks_map, confidence)

    table_id = 'Table_' + str(table_index)
    
    # get cells.
    csv = 'Table: {0}\n\n'.format(table_id)

    for row_index, cols in rows.items():
        
        for col_index, text in cols.items():
            csv += '{}'.format(text) + ";"
        csv += '\n'
        
    csv += '\n\n\n'
    return csv

def find_nth(haystack, needle, n):
    # https://stackoverflow.com/questions/1883980/find-the-nth-occurrence-of-substring-in-a-string
    start = haystack.find(needle)
    while start >= 0 and n > 1:
        start = haystack.find(needle, start+len(needle))
        n -= 1
    return start

def set_status(table, key, status, message=None):
    """Write the processing status. Raises if the write fails so the invocation is retried."""
    names = {'#status': 'status'}
    values = {':status': status}
    expr = 'set #status = :status'
    if message:
        names['#err'] = 'errorMessage'
        values[':err'] = message
        expr += ', #err = :err'
    try:
        table.update_item(Key={'id': key}, UpdateExpression=expr,
                          ExpressionAttributeNames=names, ExpressionAttributeValues=values)
    except Exception:
        logger.exception(f'Could not write status {status} for {key}')
        raise

def client_error_message(e):
    code = e.response.get('Error', {}).get('Code', '')
    if code in ('ProvisionedThroughputExceededException', 'ThrottlingException', 'LimitExceededException'):
        return 'Service is busy. Please try again shortly'
    if code in ('NoSuchKey', '404', 'NotFound'):
        return 'Uploaded file was not found'
    return 'AWS service error'

def process(event, context, workdir, state):
    bucket = event['Records'][0]['s3']['bucket']['name']
    json_key = urllib.parse.unquote_plus(event['Records'][0]['s3']['object']['key'], encoding='utf-8')
    logger.info(f'Bucket is {bucket}, key for JSON is {json_key}')
    # Get the amplify user from the prefix 
    amplify_user = json_key[find_nth(json_key,"/",1)+1:find_nth(json_key,"/",2)]
    try:
        json_content = get_json_s3(bucket, json_key)
        key = json_content["key"]
    except (ValueError, KeyError, TypeError):
        # Not a file_info document, so there is nothing to report to and retrying will not help.
        logger.warning(f'Ignoring {json_key}: not a valid file_info JSON')
        return {'result': 'Ignored'}
    state['key'] = key
    safe_segment(key, 'file name')
    safe_segment(amplify_user, 'user')
    key_name = safe_segment(json_content["keyName"], 'output name')
    file_type = json_content["file_type"]
    logger.info(f'Key for file is {key}, user {amplify_user}, type {file_type}')
    file_path = os.path.join(workdir, 'input')
    output_path = os.path.join(workdir, 'selected.pdf')

    get_s3_object(bucket, "protected/"+amplify_user+"/"+key, file_path)
    if file_type == 'pdf':
        get_pages(file_path, json_content["pages"], output_path)
        img_arr = convert_to_imgs(output_path, workdir)
    elif file_type in ('jpeg', 'jpg', 'png'):
        img_arr = [file_path]
    else:
        raise UserError('Unsupported file type')
    response = textract_img(img_arr, context)
    table_csv = get_table_csv_results(response, int(json_content["confidence"]))
    output_key = 'protected/'+ amplify_user + '/csv/' + key_name + '.csv'
    insert_into_s3(table_csv, bucket, output_key)
    return {'result': 'Success', 'Output': output_key}

def handler(event, context):
    table = boto3.resource('dynamodb', config=BOTO_CONFIG).Table(DYNAMOTABLE)
    state = {}
    workdir = tempfile.mkdtemp(prefix='job_', dir='/tmp')
    try:
        result = process(event, context, workdir, state)
        if result['result'] == 'Success':
            set_status(table, state['key'], 'Success')
        return result
    except Exception as e:
        key = state.get('key')
        if key is None:
            # Failed before we knew which status item to update. Re-raise so the failure is
            # visible in Lambda metrics and reaches the dead-letter queue.
            logger.exception('Failed before the file key was known')
            raise
        logger.exception(f'Processing failed for {key}')
        if isinstance(e, UserError):
            message = str(e)
        elif isinstance(e, botocore.exceptions.ClientError):
            message = client_error_message(e)
        elif isinstance(e, botocore.exceptions.ParamValidationError):
            message = 'AWS request was invalid'
        else:
            message = 'Could not convert data'
        set_status(table, key, 'Error', message)
        return {'result': 'Error'}
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
