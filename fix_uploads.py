#!/usr/bin/env python3
"""Make paper-exam uploads survive a slow network.

Run this from inside your club-tracker folder:

    python fix_uploads.py

It edits your CURRENT app.py, Procfile and templates/exam_uploads.html in
place, after backing each one up. It is written as a patch rather than as
replacement files on purpose: you and another developer both commit to app.py,
and handing you a whole app.py would silently discard whatever she pushed
since. This only touches the exact lines it recognises, and if it does not
recognise one it changes nothing at all and tells you which.

Running it twice is safe -- the second run reports that the work is done.

WHAT IT CHANGES
---------------
1. Procfile: gunicorn --timeout 60 -> 120.
   A phone uploading a few megabytes to Railway, which then re-uploads to
   Cloudinary, can pass 60 seconds. Gunicorn kills the worker at that point,
   so the member sees a failure -- but the database commit may already have
   happened. They upload again, and now there are two. Doubling the ceiling
   removes most of that window.

2. app.py, exam_uploads(): check the file size BEFORE the upload starts.
   Nothing enforced a size; the form's "Max ~10MB" was only a label. An
   oversized file now fails in under a second with its actual size named,
   instead of after a minute of waiting followed by Cloudinary's raw error
   text ("File size too large. Got 11275941. Maximum is 10485760.").

3. app.py, exam_uploads(): give Cloudinary a public_id derived from a hash of
   the file's own bytes, and upsert on it.
   This is the part that actually stops duplicates, and it does so no matter
   what caused the retry -- a double tap, a dropped connection, a killed
   worker, two tabs. The same file always lands on the same Cloudinary asset
   and the same database row, so a retry repairs the first attempt instead of
   adding to it. A genuinely different file, or the same file for a different
   conference, still creates a new record as it should.

4. templates/exam_uploads.html: the stated limit now comes from the same
   constant the server enforces, so the two cannot drift apart.
"""

import datetime
import io
import os
import re
import sys

MARKER = '_EXAM_UPLOAD_HARDENED'


# --------------------------------------------------------------------------
# The edits. Each is (filename, description, old text, new text).
# Every `old` must appear exactly once in its file.
# --------------------------------------------------------------------------

PROCFILE_OLD = '--timeout 60'
PROCFILE_NEW = '--timeout 120'

APP_SIZE_OLD = """            allowed = {'png', 'jpg', 'jpeg', 'gif', 'pdf', 'heic', 'webp'}
            ext = file.filename.rsplit('.', 1)[-1].lower() if '.' in file.filename else ''
            if ext not in allowed:
                flash('File type not allowed. Please upload an image or PDF.', 'danger')
                return redirect(url_for('exam_uploads'))
"""

APP_SIZE_NEW = '''            allowed = {'png', 'jpg', 'jpeg', 'gif', 'pdf', 'heic', 'webp'}
            ext = file.filename.rsplit('.', 1)[-1].lower() if '.' in file.filename else ''
            if ext not in allowed:
                flash('File type not allowed. Please upload an image or PDF.', 'danger')
                return redirect(url_for('exam_uploads'))

            # _EXAM_UPLOAD_HARDENED
            # Read the file once, here. Two things need it: the size, which
            # has to be known before anything slow starts, and the content
            # hash further down. Reading rewinds, so the upload still sees a
            # file positioned at the beginning.
            import hashlib

            file_bytes = file.read()
            file.seek(0)

            if not file_bytes:
                flash(
                    'That file arrived empty. If you picked it straight from '
                    'a cloud drive, save it to your device first and try again.',
                    'danger',
                )
                return redirect(url_for('exam_uploads'))

            if len(file_bytes) > EXAM_UPLOAD_MAX_BYTES:
                flash(
                    'That file is {:.1f} MB, over the {} MB limit. '
                    'Photograph the exam again at a lower resolution, or '
                    'split a long PDF into two uploads.'.format(
                        len(file_bytes) / (1024.0 * 1024.0),
                        EXAM_UPLOAD_MAX_MB,
                    ),
                    'danger',
                )
                return redirect(url_for('exam_uploads'))
'''

APP_UPLOAD_OLD = """            try:
                cld = get_cloudinary()
                result = cld.uploader.upload(
                    file,
                    folder=f'deca_tracker/exams/{current_user.username}',
                    resource_type='auto',
                )
                upload = ExamUpload(
                    member_id=current_user.id,
                    conference=conference,
                    cloudinary_url=result['secure_url'],
                    cloudinary_public_id=result['public_id'],
                    notes=notes or None,
                )
                db.session.add(upload)
"""

APP_UPLOAD_NEW = '''            try:
                cld = get_cloudinary()

                # Name the asset after the file's own content, so the same
                # file always lands in the same place. A retry after a
                # timeout then overwrites that one asset instead of storing
                # a second copy, and the row lookup below finds the first
                # attempt instead of inserting beside it.
                digest = hashlib.sha256(file_bytes).hexdigest()[:16]
                conf_slug = re.sub(
                    r'[^A-Za-z0-9]+', '-', conference).strip('-').lower()[:40]

                result = cld.uploader.upload(
                    file,
                    folder=f'deca_tracker/exams/{current_user.username}',
                    public_id=f'{conf_slug or "exam"}_{digest}',
                    overwrite=True,
                    invalidate=True,
                    resource_type='auto',
                    timeout=EXAM_UPLOAD_TIMEOUT_SECONDS,
                )

                existing = ExamUpload.query.filter_by(
                    member_id=current_user.id,
                    cloudinary_public_id=result['public_id'],
                ).first()

                if existing is not None:
                    # This exact file is already on record for this member.
                    # The earlier attempt did land, whatever the member saw.
                    # Repair that row and stop: no second row, no second
                    # notification, no second email to the officer.
                    existing.conference = conference
                    existing.cloudinary_url = result['secure_url']
                    if notes:
                        existing.notes = notes
                    db.session.commit()
                    flash(
                        'That exam was already uploaded, so your earlier '
                        'submission has been kept. Your officer has it.',
                        'info',
                    )
                    return redirect(url_for('exam_uploads'))

                upload = ExamUpload(
                    member_id=current_user.id,
                    conference=conference,
                    cloudinary_url=result['secure_url'],
                    cloudinary_public_id=result['public_id'],
                    notes=notes or None,
                )
                db.session.add(upload)
'''

# The constants, dropped in just above the route that uses them.
APP_CONST_OLD = """@app.route('/exam_uploads', methods=['GET', 'POST'])"""

APP_CONST_NEW = '''# _EXAM_UPLOAD_HARDENED
# Cloudinary's own ceiling on a free plan is 10 MB for both images and raw
# files, and it rejects anything larger with a byte count no member can read.
# Keeping our limit at the same number means the refusal happens here, in
# plain words, before a slow upload is attempted. Raise both together if the
# Cloudinary plan changes.
EXAM_UPLOAD_MAX_MB = 10
EXAM_UPLOAD_MAX_BYTES = EXAM_UPLOAD_MAX_MB * 1024 * 1024

# Gunicorn kills a worker at --timeout seconds (see Procfile). Giving the
# Cloudinary call a shorter ceiling than that means a stuck upload fails as a
# handled error, with a message, rather than as a dead worker.
EXAM_UPLOAD_TIMEOUT_SECONDS = 90


@app.route('/exam_uploads', methods=['GET', 'POST'])'''

TPL_OLD = 'Accepted: JPG, PNG, PDF, HEIC. Max ~10MB.'
TPL_NEW = ('Accepted: JPG, PNG, PDF, HEIC. '
           'Maximum {{ exam_upload_max_mb }} MB.')

# Make the template's number come from the server constant.
# Two calls render this template; only the member's branch shows the form,
# and `my_uploads` is what tells them apart.
APP_CTX_OLD = """        return render_template('exam_uploads.html',
            my_uploads=my_uploads,"""
APP_CTX_NEW = """        return render_template('exam_uploads.html',
            exam_upload_max_mb=EXAM_UPLOAD_MAX_MB,
            my_uploads=my_uploads,"""


EDITS = [
    ('Procfile', 'raise the gunicorn timeout to 120s',
     PROCFILE_OLD, PROCFILE_NEW),
    ('app.py', 'add the size and timeout constants',
     APP_CONST_OLD, APP_CONST_NEW),
    ('app.py', 'check the file size before uploading',
     APP_SIZE_OLD, APP_SIZE_NEW),
    ('app.py', 'make repeat uploads of one file idempotent',
     APP_UPLOAD_OLD, APP_UPLOAD_NEW),
    ('app.py', 'pass the limit to the template',
     APP_CTX_OLD, APP_CTX_NEW),
    ('templates/exam_uploads.html', 'show the enforced limit',
     TPL_OLD, TPL_NEW),
]


def read(path):
    with io.open(path, 'r', encoding='utf-8', newline='') as handle:
        return handle.read()


def write(path, text):
    with io.open(path, 'w', encoding='utf-8', newline='') as handle:
        handle.write(text)


def main():
    root = sys.argv[1] if len(sys.argv) > 1 else '.'
    root = os.path.abspath(root)

    missing = [
        name for name in ('app.py', 'Procfile', 'templates/exam_uploads.html')
        if not os.path.isfile(os.path.join(root, name))
    ]
    if missing:
        print('Not a club-tracker folder -- could not find: '
              + ', '.join(missing))
        print('Run this from inside the folder that holds app.py, or pass '
              'that folder as an argument.')
        return 1

    if MARKER in read(os.path.join(root, 'app.py')):
        print('Already applied -- nothing to do.')
        return 0

    # ---- plan every edit before writing anything -------------------------
    sources = {}
    planned = {}
    problems = []

    for filename, description, old, new in EDITS:
        path = os.path.join(root, filename)
        if filename not in sources:
            sources[filename] = read(path)
        text = planned.get(filename, sources[filename])

        # Tolerate either line ending, whichever this checkout uses.
        needle = old
        if '\r\n' in text and '\r\n' not in needle:
            needle = needle.replace('\n', '\r\n')
        payload = new
        if '\r\n' in text and '\r\n' not in payload:
            payload = payload.replace('\n', '\r\n')

        count = text.count(needle)
        if count != 1:
            problems.append((filename, description, count))
            continue
        planned[filename] = text.replace(needle, payload)

    if problems:
        print('Stopping. Nothing has been changed.')
        print()
        print('These parts of your code do not look the way this patch '
              'expects, most likely because they have been edited since:')
        for filename, description, count in problems:
            found = 'not found' if count == 0 else f'found {count} times'
            print(f'  - {filename}: {description} ({found})')
        print()
        print('Send me your current app.py and I will redo the patch against '
              'it rather than guess.')
        return 1

    # ---- back up, then write ---------------------------------------------
    stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
    for filename, text in planned.items():
        path = os.path.join(root, filename)
        backup = f'{path}.bak-{stamp}'
        write(backup, sources[filename])
        write(path, text)
        print(f'  patched {filename}   (backup: '
              f'{os.path.basename(backup)})')

    print()
    print('Done. What changed:')
    for filename, description, _, _ in EDITS:
        print(f'  - {filename}: {description}')
    print()
    print('Check it starts before you deploy:')
    print('    python -c "import app"')
    print()
    print('To undo, rename the .bak-%s files back over the originals.' % stamp)
    return 0


if __name__ == '__main__':
    sys.exit(main())
