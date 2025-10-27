from flask import Flask, render_template, request, send_file, redirect, url_for, abort, jsonify
import os
import tempfile
import shutil
import zipfile
import io
import xml.etree.ElementTree as ET
from datetime import datetime
import uuid
import json
import requests
import re
# import webbrowser
# from threading import Timer

app = Flask(__name__)

# In-memory job registry: job_id -> { 'workdir': str, 'outputs_dir': str, 'jlds_dir': str, 'final_content_dir': str, 'jld_files': [str] }
JOBS = {}

# Absolute destination for Content_JLD as requested
FINAL_CONTENT_ABS = r"C:\Users\2068592\OneDrive - Cognizant\Desktop\PRS\Final JLD\Content_JLD"
os.makedirs(FINAL_CONTENT_ABS, exist_ok=True)

# Backup destination on ZIP download
BACKUP_CONTENT_ABS = r"C:\Users\2068592\OneDrive - Cognizant\Desktop\PRS\Final JLD\Content_JLD"
os.makedirs(BACKUP_CONTENT_ABS, exist_ok=True)

# External Import API configuration via environment
IMPORT_API_URL = os.environ.get('IMPORT_API_URL', 'http://localhost:30600/rest/api/submit-job/MoveToICM')
IMPORT_API_TOKEN = os.environ.get('IMPORT_API_TOKEN', None)  # Optional Bearer token
# Optional extra headers as JSON string, e.g. {"x-api-key":"abc"}
IMPORT_API_HEADERS_JSON = os.environ.get('IMPORT_API_HEADERS_JSON', None)


# Global variables for firstpart.txt and secondpart.txt content
FIRSTPART_CONTENT = r"""{
    "InteractivePlusJsonDefinition": {
        "Type": "Block",
        "Master": "map://interactive/BaseTemplates/ESISBaseTemplate.wfd",
        "Subject": "",
        "SupportedChannels": [
            "Print",
            "Email",
            "SMS"
        ],
        "HtmlContent": false,
        "Nodes": [
            {
                "LocalPath": [
                    "Flows",
                    "BodyFlow"
                ],
                "Class": "Flow",
                "LockedWebNode": true,
                "Type": "Simple",
                "Width": 0.186182,
                "Content": [
                    1,
                    2,
                    3
                ],
                "DocxLock": "Inherit",
                "IsInsertPoint": false,
                "WebEditingType": "Section",
                "SectionFlow": true,
                "FlowUsageLogging": false,
                "AllowBlockOnlyOnce": false
            },
            {
                "NodePath": [
                    "ParagraphStyles",
                    "Normal"
                ],
                "Cls": "ParaStyle"
            },
            {
                "NodePath": [
                    "TextStyles",
                    "PartialEmpty"
                ],
                "Cls": "TextStyle"
            },
            {
                "LocalPath": [
                    "Flows",
                    "Flow D 1"
                ],
                "Class": "Flow",
                "CustomProperty": "{\"customName\":\"Block 1\"}",
                "LockedWebNode": true,
                "Type": "Simple",
                "Width": 0.2,
                "Content": [1,2,"
"""
SECONDPART_CONTENT = r""""],
                "DocxLock": "Inherit",
                "IsInsertPoint": false,
                "SectionFlow": false,
                "FlowUsageLogging": false,
                "AllowBlockOnlyOnce": false,
                "LowercaseFirstCharacterOfNextFlow": false,
                "AcceptLowercasingRuleFromPreviousFlow": false
            }
        ]
    }
}"""


def minify_xml(xml_string: str) -> str:
    root = ET.fromstring(xml_string)
    minified_xml_bytes = ET.tostring(root, encoding='utf-8', method='xml')
    minified_xml = minified_xml_bytes.decode('utf-8')
    minified_xml = ''.join(minified_xml.splitlines())
    minified_xml = minified_xml.replace('\n', '')
    return minified_xml


def generate_flow_content_xml(coverage_xml_path: str, output_flow_xml_path: str) -> None:
    tree = ET.parse(coverage_xml_path)
    root = tree.getroot()
    with open(output_flow_xml_path, 'w', encoding='utf-8') as file:
        for flow_elem in root.findall('.//Layout/Flow'):
            flow_xml = ET.tostring(flow_elem, encoding='unicode')
            minified = minify_xml(flow_xml)
            file.write(minified + '\n')


def get_local_text(root: ET.Element, local: str) -> str:
    for el in root.iter():
        tag = el.tag.split('}', 1)[-1]
        if tag == local and el.text:
            return el.text.strip()
    return ''


def create_jlds_from_flow(flow_content_path: str, output_jlds_dir: str) -> None:
    os.makedirs(output_jlds_dir, exist_ok=True)

    # First pass: build id -> name map (Name with spaces replaced by underscores)
    id_to_name = {}
    with open(flow_content_path, 'r', encoding='utf-8') as fh:
        for line in fh:
            xml = line.strip()
            # Replace <BR /> with a temporary placeholder for JSON compatibility
            xml = xml.replace('<BR />', '{{BR_PLACEHOLDER}}')
            try:
                root = ET.fromstring(xml)
            except Exception:
                continue
            fid = get_local_text(root, 'Id')
            fname = get_local_text(root, 'Name')
            if fid and fname:
                id_to_name[fid] = fname.replace(' ', '_')

    processed = set()

    # Second pass: write JLDs for flows with content; name by Name (no Id fallback)
    with open(flow_content_path, 'r', encoding='utf-8') as fh:
        for line in fh:
            xml = line.strip()
            # Replace <BR /> with a temporary placeholder for JSON compatibility
            xml = xml.replace('<BR />', '{{BR_PLACEHOLDER}}')
            try:
                root = ET.fromstring(xml)
            except Exception:
                continue

            fid = get_local_text(root, 'Id')
            if not fid or fid in processed:
                continue

            base_name = id_to_name.get(fid, '')
            if not base_name:
                # Skip flows with no Name per requirement
                continue

            # Generate filename with Name_Date_Time format
            current_time = datetime.now().strftime("%Y%m%d_%H%M%S")
            filename = f'{base_name}_{current_time}.jld'

            text_tags = root.findall('.//FlowContent/P/T')
            contents = []
            for t in text_tags or []:
                if t.text and t.text.strip():
                    contents.append(t.text)
            if not contents:
                continue

            # Write the raw string content to the JLD file
            jld_content = ' ",1," '.join(contents)
            
            path = os.path.join(output_jlds_dir, filename)
            with open(path, 'w', encoding='utf-8') as out:
                out.write(jld_content)

            print(f"Created JLD: Name='{base_name}', Filename='{filename}'")
            processed.add(fid)


def separate_jlds(input_jlds_dir: str, final_base_dir: str) -> None:
    # Use hardcoded content directly, no json.loads initially
    content1 = FIRSTPART_CONTENT
    content2 = SECONDPART_CONTENT

    content_folder = os.path.join(final_base_dir, 'Content_JLD')
    empty_folder = os.path.join(final_base_dir, 'Empty_JLD')
    os.makedirs(content_folder, exist_ok=True)
    os.makedirs(empty_folder, exist_ok=True)

    file_list = [f for f in os.listdir(input_jlds_dir) if os.path.isfile(os.path.join(input_jlds_dir, f))]

    for filename in file_list:
        src = os.path.join(input_jlds_dir, filename)
        with open(src, 'r', encoding='utf-8') as f:
            contents = f.read()

        if contents.strip():
            combined = f'{content1}{contents}{content2}'
            dst = os.path.join(content_folder, filename)
        else:
            combined = f'{content1}{content2}' # If no content, combine firstpart and secondpart only
            dst = os.path.join(empty_folder, filename)
            
        with open(dst, 'w', encoding='utf-8') as out:
            out.write(combined)


def zip_directory(base_path: str) -> bytes:
    mem = io.BytesIO()
    with zipfile.ZipFile(mem, 'w', zipfile.ZIP_DEFLATED) as z:
        for root_dir, _, files in os.walk(base_path):
            for f in files:
                abs_p = os.path.join(root_dir, f)
                rel_p = os.path.relpath(abs_p, base_path)
                z.write(abs_p, arcname=rel_p)
    mem.seek(0)
    return mem.read()


def copy_tree(src: str, dst: str) -> None:
    os.makedirs(dst, exist_ok=True)
    for root_dir, _, files in os.walk(src):
        rel = os.path.relpath(root_dir, src)
        target = os.path.join(dst, rel) if rel != '.' else dst
        os.makedirs(target, exist_ok=True)
        for f in files:
            shutil.copy2(os.path.join(root_dir, f), os.path.join(target, f))


@app.route('/', methods=['GET'])
def index():
    return render_template('index.html', folder_name='')


@app.route('/process', methods=['POST'])
def process():
    if 'coverage_xml' not in request.files:
        # Check for multiple files if a directory was selected
        if not request.files: # No files at all
            abort(400, description='No files uploaded.')

    # Read destination folder under Blocks from form
    folder_name = (request.form.get('folder') or '').strip()

    workdir = tempfile.mkdtemp(prefix='prs_work_')
    uploads_dir = os.path.join(workdir, 'uploads')
    os.makedirs(uploads_dir, exist_ok=True)
    outputs_dir = os.path.join(workdir, 'outputs')
    os.makedirs(outputs_dir, exist_ok=True)

    all_jld_files_generated = []

    # Handle multiple XML files from folder upload
    for uploaded_file_key in request.files:
        coverage_file = request.files[uploaded_file_key]
        if not coverage_file.filename or not coverage_file.filename.lower().endswith('.xml'):
            continue # Skip non-XML files or empty filenames

        # Sanitize filename to prevent directory traversal issues
        original_filename = os.path.basename(coverage_file.filename)
        coverage_xml_path = os.path.join(uploads_dir, original_filename)
        coverage_file.save(coverage_xml_path)

        # Create a unique output flow XML path for each input XML
        base_filename_no_ext = os.path.splitext(original_filename)[0]
        flow_dir = os.path.join(outputs_dir, 'Output Flow XML')
        os.makedirs(flow_dir, exist_ok=True)
        flow_content_path = os.path.join(flow_dir, f'flow_content_{base_filename_no_ext}.xml')
        generate_flow_content_xml(coverage_xml_path, flow_content_path)

        jlds_dir = os.path.join(outputs_dir, f'Output JLDs_{base_filename_no_ext}') # Unique JLD dir for each XML
        create_jlds_from_flow(flow_content_path, jlds_dir)

        # Collect JLD files from this batch
        if os.path.isdir(jlds_dir):
            for jld_file in os.listdir(jlds_dir):
                if jld_file.lower().endswith('.jld'):
                    all_jld_files_generated.append(os.path.join(jlds_dir, jld_file))

    if not all_jld_files_generated:
        abort(400, description='No valid XML files processed or no JLDs generated.')

    # Process all generated JLDs together for separation
    temp_combined_jlds_dir = tempfile.mkdtemp(prefix='temp_combined_jlds_')
    for src_jld_path in all_jld_files_generated:
        shutil.copy(src_jld_path, temp_combined_jlds_dir)
    
    final_jld_dir = os.path.join(outputs_dir, 'Final JLD')
    separate_jlds(temp_combined_jlds_dir, final_jld_dir)
    shutil.rmtree(temp_combined_jlds_dir) # Clean up temporary combined JLDs

    generated_content_dir = os.path.join(final_jld_dir, 'Content_JLD')
    if os.path.isdir(generated_content_dir):
        copy_tree(generated_content_dir, FINAL_CONTENT_ABS)

    job_id = uuid.uuid4().hex
    content_files = []
    if os.path.isdir(generated_content_dir):
        content_files = sorted([f for f in os.listdir(generated_content_dir) if f.lower().endswith('.jld')])

    JOBS[job_id] = {
        'workdir': workdir,
        'outputs_dir': outputs_dir,
        'jlds_dir': outputs_dir, # This now points to the overall outputs, not specific jlds_dir
        'final_content_dir': generated_content_dir,
        'jld_files': content_files,
    }

    return render_template('index.html', job_id=job_id, jld_files=content_files, folder_name=folder_name)


@app.route('/process_single', methods=['POST'])
def process_single():
    if 'coverage_xml' not in request.files:
        abort(400, description='No XML file uploaded.')

    # Read destination folder under Blocks from form
    folder_name = (request.form.get('folder') or '').strip()

    workdir = tempfile.mkdtemp(prefix='prs_work_')
    uploads_dir = os.path.join(workdir, 'uploads')
    os.makedirs(uploads_dir, exist_ok=True)
    outputs_dir = os.path.join(workdir, 'outputs')
    os.makedirs(outputs_dir, exist_ok=True)

    all_jld_files_generated = []

    # Handle single XML file
    coverage_file = request.files['coverage_xml']
    if not coverage_file.filename or not coverage_file.filename.lower().endswith('.xml'):
        abort(400, description='Invalid file type. Please upload an XML file.')

    # Sanitize filename to prevent directory traversal issues
    original_filename = os.path.basename(coverage_file.filename)
    coverage_xml_path = os.path.join(uploads_dir, original_filename)
    coverage_file.save(coverage_xml_path)

    # Create output flow XML path
    base_filename_no_ext = os.path.splitext(original_filename)[0]
    flow_dir = os.path.join(outputs_dir, 'Output Flow XML')
    os.makedirs(flow_dir, exist_ok=True)
    flow_content_path = os.path.join(flow_dir, f'flow_content_{base_filename_no_ext}.xml')
    generate_flow_content_xml(coverage_xml_path, flow_content_path)

    jlds_dir = os.path.join(outputs_dir, f'Output JLDs_{base_filename_no_ext}')
    create_jlds_from_flow(flow_content_path, jlds_dir)

    # Collect JLD files from this single XML
    if os.path.isdir(jlds_dir):
        for jld_file in os.listdir(jlds_dir):
            if jld_file.lower().endswith('.jld'):
                all_jld_files_generated.append(os.path.join(jlds_dir, jld_file))

    if not all_jld_files_generated:
        abort(400, description='No JLDs generated from the XML file.')

    # Process generated JLDs for separation
    temp_combined_jlds_dir = tempfile.mkdtemp(prefix='temp_combined_jlds_')
    for src_jld_path in all_jld_files_generated:
        shutil.copy(src_jld_path, temp_combined_jlds_dir)
    
    final_jld_dir = os.path.join(outputs_dir, 'Final JLD')
    separate_jlds(temp_combined_jlds_dir, final_jld_dir)
    shutil.rmtree(temp_combined_jlds_dir) # Clean up temporary combined JLDs

    generated_content_dir = os.path.join(final_jld_dir, 'Content_JLD')
    if os.path.isdir(generated_content_dir):
        # Create a subfolder with the filename (without .xml extension) inside FINAL_CONTENT_ABS
        filename_without_ext = base_filename_no_ext
        subfolder_path = os.path.join(FINAL_CONTENT_ABS, filename_without_ext)
        os.makedirs(subfolder_path, exist_ok=True)
        
        # Copy all JLD files to the subfolder
        copy_tree(generated_content_dir, subfolder_path)

    job_id = uuid.uuid4().hex
    content_files = []
    if os.path.isdir(generated_content_dir):
        content_files = sorted([f for f in os.listdir(generated_content_dir) if f.lower().endswith('.jld')])

    JOBS[job_id] = {
        'workdir': workdir,
        'outputs_dir': outputs_dir,
        'jlds_dir': outputs_dir,
        'final_content_dir': generated_content_dir,
        'jld_files': content_files,
        'processed_file': original_filename,
    }

    return jsonify({
        'job_id': job_id,
        'jld_files': content_files,
        'folder_name': folder_name,
        'processed_file': original_filename
    })


@app.route('/download_outputs/<job_id>', methods=['GET'])
def download_outputs(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        abort(404)

    # Copy Content_JLD to backup path
    content_dir = os.path.join(job['outputs_dir'], 'Final JLD', 'Content_JLD')
    if os.path.isdir(content_dir):
        for root_dir, _, files in os.walk(content_dir):
            rel = os.path.relpath(root_dir, content_dir)
            dst_dir = os.path.join(BACKUP_CONTENT_ABS, rel) if rel != '.' else BACKUP_CONTENT_ABS
            os.makedirs(dst_dir, exist_ok=True)
            for f in files:
                src_path = os.path.join(root_dir, f)
                dst_path = os.path.join(dst_dir, f)
                shutil.copy2(src_path, dst_path)

    zip_bytes = zip_directory(job['outputs_dir'])
    return send_file(
        io.BytesIO(zip_bytes),
        mimetype='application/zip',
        as_attachment=True,
        download_name='prs_outputs.zip'
    )


def post_to_import_api(payload: dict):
    if IMPORT_API_URL:
        try:
            headers = { 'Content-Type': 'application/json' }
            if IMPORT_API_TOKEN:
                headers['Authorization'] = f'Bearer {IMPORT_API_TOKEN}'
            if IMPORT_API_HEADERS_JSON:
                try:
                    extra = json.loads(IMPORT_API_HEADERS_JSON)
                    if isinstance(extra, dict):
                        headers.update(extra)
                except Exception:
                    pass
            resp = requests.post(IMPORT_API_URL, headers=headers, json=payload, timeout=30)
            return resp.status_code, resp.text
        except Exception as e:
            return 500, str(e)
    return 200, json.dumps({'status': 'simulated', 'payload': payload})


@app.route('/import_api/all/<job_id>', methods=['POST'])
def import_api_all(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        return jsonify({"status": 404, "response": "Job not found"}), 404
    
    body = request.get_json(silent=True) or {}
    folder = (body.get('folder') or '').strip()
    if not folder:
        return jsonify({"status": 400, "response": "Missing 'folder' in request body"}), 400
    
    # Get the processed file name from the job
    processed_file = job.get('processed_file', '')
    if processed_file:
        # Remove .xml extension to get the subfolder name
        subfolder_name = os.path.splitext(processed_file)[0]
        input_path = os.path.join(FINAL_CONTENT_ABS, subfolder_name) + "\\"
    else:
        input_path = FINAL_CONTENT_ABS + "\\"
    
    payload = {
        "InputPath": input_path,
        "OutputPath": f"vcs:\\Interactive\\Vital\\Blocks\\{folder}",
        "Path": "yes"
    }
    code, text = post_to_import_api(payload)
    return jsonify({"status": code, "response": text}), code


@app.route('/import_api/one/<job_id>/<filename>', methods=['POST'])
def import_api_one(job_id: str, filename: str):
    job = JOBS.get(job_id)
    if not job:
        return jsonify({"status": 404, "response": "Job not found"}), 404
    
    body = request.get_json(silent=True) or {}
    folder = (body.get('folder') or '').strip()
    if not folder:
        return jsonify({"status": 400, "response": "Missing 'folder' in request body"}), 400
    
    # Get the processed file name from the job
    processed_file = job.get('processed_file', '')
    if processed_file:
        # Remove .xml extension to get the subfolder name
        subfolder_name = os.path.splitext(processed_file)[0]
        input_path = os.path.join(FINAL_CONTENT_ABS, subfolder_name, filename)
    else:
        input_path = os.path.join(FINAL_CONTENT_ABS, filename)
    
    payload = {
        "InputPath": input_path,
        "OutputPath": f"vcs:\\Interactive\\Vital\\Blocks\\{folder}",
        "Path": "no"
    }
    code, text = post_to_import_api(payload)
    return jsonify({"status": code, "response": text}), code


@app.route('/edit_jld_content/<job_id>/<filename>', methods=['POST'])
def edit_jld_content(job_id: str, filename: str):
    job = JOBS.get(job_id)
    if not job:
        abort(404)

    file_path = os.path.join(job['final_content_dir'], filename)
    if not os.path.exists(file_path):
        abort(404)

    new_content = request.json.get('content', '')
    if new_content is None:
        abort(400, description="Missing 'content' in request body")

    try:
        # Read whole file as text and replace between Content[" and "]
        with open(file_path, 'r', encoding='utf-8') as f:
            file_text = f.read()
        
        # Find the last node's Content array
        marker = '"Content": ['
        idx = file_text.rfind(marker)  # Use rfind to get the last occurrence
        if idx == -1:
            return jsonify({'status': 'error', 'message': 'Content section not found in JLD file.'}), 400
        
        # Find the opening quote after the marker
        first_quote = file_text.find('"', idx + len(marker))
        if first_quote == -1:
            return jsonify({'status': 'error', 'message': 'Opening quote for content not found.'}), 400
        first_quote += 1  # move past the opening quote
        
        # Find the end of the content which should be the sequence "]
        end_seq = '"]'
        end_idx = file_text.find(end_seq, first_quote)
        if end_idx == -1:
            return jsonify({'status': 'error', 'message': 'End of content ("] ) not found.'}), 400
        
        # Escape the new content properly for JSON
        # Replace newlines with \n, quotes with \", and backslashes with \\
        safe_new_content = new_content.replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n').replace('\r', '\\r').replace('\t', '\\t')
        
        # Replace the content
        updated = file_text[:first_quote] + safe_new_content + file_text[end_idx:]
        
        with open(file_path, 'w', encoding='utf-8') as f:
            f.write(updated)
        
        # Also save to the permanent local folder
        # Get the processed file name from the job to determine the subfolder
        processed_file = job.get('processed_file', '')
        if processed_file:
            # Remove .xml extension to get the subfolder name
            subfolder_name = os.path.splitext(processed_file)[0]
            permanent_file_path = os.path.join(FINAL_CONTENT_ABS, subfolder_name, filename)
        else:
            permanent_file_path = os.path.join(FINAL_CONTENT_ABS, filename)
        
        try:
            # Ensure the directory exists
            os.makedirs(os.path.dirname(permanent_file_path), exist_ok=True)
            # Write the updated content, replacing the existing file
            with open(permanent_file_path, 'w', encoding='utf-8') as f:
                f.write(updated)
            print(f"Successfully updated permanent file: {permanent_file_path}")
        except Exception as e:
            # Log but don't fail the main operation
            print(f"Warning: Could not save to permanent folder {permanent_file_path}: {e}")
            return jsonify({'status': 'error', 'message': f'Failed to save to permanent folder: {e}'}), 500
        
        return jsonify({'status': 'success', 'message': 'File updated successfully.'})
    except IOError as e:
        return jsonify({'status': 'error', 'message': f'Failed to write file: {e}'}), 500
    except Exception as e:
        return jsonify({'status': 'error', 'message': f'Error processing JLD file: {e}'}), 500


@app.route('/get_jld_content/<job_id>/<filename>', methods=['GET'])
def get_jld_content(job_id: str, filename: str):
    job = JOBS.get(job_id)
    if not job:
        abort(404)

    # Get the processed file name from the job to determine the subfolder
    processed_file = job.get('processed_file', '')
    if processed_file:
        # Remove .xml extension to get the subfolder name
        subfolder_name = os.path.splitext(processed_file)[0]
        file_path = os.path.join(FINAL_CONTENT_ABS, subfolder_name, filename)
    else:
        file_path = os.path.join(FINAL_CONTENT_ABS, filename)
    
    if not os.path.exists(file_path):
        # Fallback to job directory
        file_path = os.path.join(job['final_content_dir'], filename)
        if not os.path.exists(file_path):
            abort(404)

    try:
        # Read whole file as text and extract between Content[" and "]
        with open(file_path, 'r', encoding='utf-8') as f:
            file_text = f.read()
        
        # Find the last node's Content array
        marker = '"Content": ['
        idx = file_text.rfind(marker)  # Use rfind to get the last occurrence
        if idx == -1:
            return jsonify({'content': ''})
        
        # Find the opening quote after the marker
        first_quote = file_text.find('"', idx + len(marker))
        if first_quote == -1:
            return jsonify({'content': ''})
        first_quote += 1  # move past the opening quote
        
        # Find the end of the content which should be the sequence "]
        end_seq = '"]'
        end_idx = file_text.find(end_seq, first_quote)
        if end_idx == -1:
            return jsonify({'content': ''})
        
        # Extract the content
        raw = file_text[first_quote:end_idx]
        
        # Unescape common JSON escapes for display
        raw = raw.replace('\\"', '"').replace('\\n', '\n').replace('\\r', '\r').replace('\\t', '\t').replace('\\\\', '\\')
        
        return jsonify({'content': raw})
    except Exception as e:
        return jsonify({'content': '', 'error': str(e)}), 500


@app.route('/download_single_jld/<job_id>/<filename>', methods=['GET'])
def download_single_jld(job_id: str, filename: str):
    job = JOBS.get(job_id)
    if not job:
        abort(404)

    # Get the processed file name from the job to determine the subfolder
    processed_file = job.get('processed_file', '')
    if processed_file:
        # Remove .xml extension to get the subfolder name
        subfolder_name = os.path.splitext(processed_file)[0]
        file_path = os.path.join(FINAL_CONTENT_ABS, subfolder_name, filename)
    else:
        file_path = os.path.join(FINAL_CONTENT_ABS, filename)
    
    if not os.path.exists(file_path):
        # Fallback to job directory
        file_path = os.path.join(job['final_content_dir'], filename)
        if not os.path.exists(file_path):
            abort(404)

    return send_file(
        file_path,
        mimetype='application/json',
        as_attachment=True,
        download_name=filename
    )


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True)
    # # Set the URL you want to open
    # url = "http://127.0.0.1:5000/"

    # # Use a timer to delay opening the browser slightly, ensuring the server has started
    # Timer(1, lambda: webbrowser.open_new(url)).start()
    
    # # Run the application (Note: We remove debug=True for the final EXE)
    # # Also, remove host='0.0.0.0' or the port if you were using them in your development run() call.
    # app.run()
     