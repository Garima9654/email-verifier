import csv
import io
import os
import re
import uuid
import dns.resolver
import smtplib
from flask import Flask, request, jsonify, Response, render_template
from tempfile import NamedTemporaryFile
import threading

app = Flask(__name__)

print("🔥 VERIFIER RUNNING 🔥")

EMAIL_REGEX = re.compile(r"[^@]+@[^@]+\.[^@]+")
DISPOSABLE_DOMAINS = {
    "mailinator.com",
    "10minutemail.com",
    "guerrillamail.com"
}
ROLE_BASED_PREFIXES = {
    "info",
    "support",
    "admin",
    "sales",
    "contact"
}

data = {}


def check_email(email):
    if not EMAIL_REGEX.match(email):
        return "invalid", "bad_syntax"

    domain = email.split("@")[1]
    local = email.split("@")[0]

    if domain.lower() in DISPOSABLE_DOMAINS:
        return "invalid", "disposable_domain"

    if local.lower() in ROLE_BASED_PREFIXES:
        return "invalid", "role_based"

    try:
        records = dns.resolver.resolve(domain, "MX")
        mx_record = str(records[0].exchange)
    except Exception:
        return "invalid", "no_mx"

    try:
        server = smtplib.SMTP(timeout=10)
        server.connect(mx_record)
        server.helo("example.com")
        server.mail("probe@example.com")

        code, _ = server.rcpt(
            f"doesnotexist123@{domain}"
        )

        server.quit()

        if code == 250:
            return "risky", "domain_accepts_all"

    except Exception:
        pass

    def smtp_check():
        try:
            server = smtplib.SMTP(timeout=10)
            server.connect(mx_record)
            server.helo("example.com")
            server.mail("verifier@example.com")

            code, _ = server.rcpt(email)

            server.quit()

            return code

        except Exception:
            return None

    code = smtp_check()

    if code in [421, 450, 451, 452, 503]:
        import time
        time.sleep(5)
        code = smtp_check()

    if code == 250:
        return "valid", "smtp_ok"

    elif code is None:
        return "risky", "smtp_timeout"

    elif code in [421, 450, 451, 452, 503]:
        return "risky", f"smtp_soft_fail_{code}"

    elif code == 550:
        return "invalid", "smtp_reject"

    else:
        return "invalid", f"smtp_{code}"


@app.route("/")
def home():
    print("HOME ROUTE CALLED")
    return render_template("index.html")


@app.route("/verify", methods=["POST"])
def verify():
    job_id = str(uuid.uuid4())

    if "file" not in request.files:
        return jsonify({
            "error": "No file uploaded"
        }), 400

    file = request.files["file"]

    if not file.filename:
        return jsonify({
            "error": "No filename provided"
        }), 400

    try:
        content = file.read().decode("utf-8")
        reader = list(
            csv.DictReader(
                io.StringIO(content)
            )
        )
    except Exception:
        return jsonify({
            "error": "Invalid CSV file"
        }), 400

    if not reader:
        return jsonify({
            "error": "CSV file is empty"
        }), 400

    total = len(reader)

    email_field = next(
        (
            field
            for field in reader[0].keys()
            if field.lower().strip() == "email"
        ),
        None
    )

    if not email_field:
        return jsonify({
            "error": "CSV must contain an email column"
        }), 400

    output = io.StringIO()

    fieldnames = list(reader[0].keys()) + [
        "status",
        "reason"
    ]

    writer = csv.DictWriter(
        output,
        fieldnames=fieldnames
    )

    writer.writeheader()

    data[job_id] = {
        "progress": 0,
        "row": 0,
        "total": total,
        "log": "",
        "cancel": False,
        "output": output,
        "writer": writer,
        "records": reader,
        "email_field": email_field,
        "filename": file.filename
    }

    def run():
        for i, row in enumerate(reader, start=1):

            if data[job_id]["cancel"]:
                data[job_id]["log"] = (
                    f"❌ Canceled job {job_id}"
                )
                break

            email = (
                row.get(email_field) or ""
            ).strip()

            if not email:
                status = "invalid"
                reason = "empty_email"
            else:
                status, reason = check_email(email)

            row["status"] = status
            row["reason"] = reason

            writer.writerow(row)

            percent = int((i / total) * 100)

            data[job_id].update({
                "progress": percent,
                "row": i,
                "log": (
                    f"✅ {email} → "
                    f"{status} ({reason})"
                )
            })

        output = data[job_id]["output"]

        output.seek(0)

        temp = NamedTemporaryFile(
            delete=False,
            suffix=".csv",
            mode="w+"
        )

        temp.write(output.read())
        temp.flush()
        temp.seek(0)

        data[job_id]["file_path"] = temp.name

    threading.Thread(
        target=run,
        daemon=True
    ).start()

    return jsonify({
        "job_id": job_id
    })


@app.route("/progress")
def progress():
    job_id = request.args.get("job_id")

    job = data.get(job_id)

    if not job:
        return jsonify({
            "error": "Invalid job ID"
        }), 404

    return jsonify({
        "percent": job.get("progress", 0),
        "row": job.get("row", 0),
        "total": job.get("total", 0)
    })


@app.route("/log")
def log():
    job_id = request.args.get("job_id")

    job = data.get(job_id)

    if not job:
        return Response(
            "Invalid job ID",
            status=404,
            mimetype="text/plain"
        )

    return Response(
        job.get("log", ""),
        mimetype="text/plain"
    )


@app.route("/cancel", methods=["POST"])
def cancel():
    job_id = request.args.get("job_id")

    if job_id in data:
        data[job_id]["cancel"] = True

    return "", 204


@app.route("/download")
def download():
    job_id = request.args.get("job_id")
    filter_type = request.args.get(
        "type",
        "all"
    )

    job = data.get(job_id)

    if not job:
        return "Invalid job ID", 404

    job["output"].seek(0)

    reader = list(
        csv.DictReader(
            job["output"]
        )
    )

    if not reader:
        return "No data available", 404

    if filter_type == "valid":
        filtered = [
            row
            for row in reader
            if row["status"] == "valid"
        ]

    elif filter_type == "risky":
        filtered = [
            row
            for row in reader
            if row["status"] == "risky"
        ]

    elif filter_type == "risky_invalid":
        filtered = [
            row
            for row in reader
            if row["status"]
            in ("risky", "invalid")
        ]

    else:
        filtered = reader

    output = io.StringIO()

    writer = csv.DictWriter(
        output,
        fieldnames=reader[0].keys()
    )

    writer.writeheader()

    for row in filtered:
        writer.writerow(row)

    output.seek(0)

    download_name = (
        f"{filter_type}-"
        f"galadon-"
        f"{job['filename']}"
    )

    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={
            "Content-Disposition":
                f"attachment; "
                f"filename={download_name}"
        }
    )


if __name__ == "__main__":
    port = int(
        os.environ.get(
            "PORT",
            5050
        )
    )

    app.run(
        host="0.0.0.0",
        port=port,
        debug=False
    )