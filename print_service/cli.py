import argparse
import json
import sys
from .factory import create_service
from .errors import PrintError


def main(argv=None, *, service=None):
    parser = argparse.ArgumentParser(prog="printer", description="PDF printing with persistent jobs and request deduplication.")
    parser.add_argument("--data-dir", help="Database/spool directory; default: MCP_PRINTER_DATA_DIR or project/data.")
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="List configured queues.")
    printing = commands.add_parser("print", help="Print one copy unless --dry-run is used.")
    printing.add_argument("pdf")
    printing.add_argument("--printer")
    printing.add_argument("--request-id", help="Reuse for retries; a fresh ID means a new print job.")
    printing.add_argument("--dry-run", action="store_true")
    jobs = commands.add_parser("jobs", help="List service-owned jobs.")
    jobs.add_argument("--limit", type=int, default=20)
    status = commands.add_parser("status", help="Read a service job and refresh queue status.")
    status.add_argument("job_id")
    status.add_argument("--no-refresh", action="store_true")
    cancel = commands.add_parser("cancel", help="Attempt cancellation of a service-owned job.")
    cancel.add_argument("job_id")
    for command in [listing, printing, jobs, status, cancel]:
        command.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        service = service or create_service(args.data_dir)
        if args.command == "list":
            printers = service.list_printers()
            data = {"printers": [p.to_dict() for p in printers]}
            text = "\n".join(f"{p.printer_id}\t{p.state}" + ("\t(default)" if p.is_default else "") for p in printers) or "No configured queues."
        elif args.command == "print" and args.dry_run:
            plan = service.prepare_pdf(args.pdf, args.printer)
            data = plan.to_dict()
            text = f"Ready: {plan.pages} page(s), one copy, queue {plan.printer_id}. Dry run: nothing submitted."
        elif args.command == "jobs":
            records = service.list_jobs(args.limit)
            data = {"jobs": [j.to_dict() for j in records]}
            text = "\n".join(f"{j.job_id}\t{j.state}\t{j.native_job_id or '-'}\trequest={j.request_id}" for j in records) or "No tracked jobs."
        else:
            if args.command == "print":
                job = service.submit_pdf(args.pdf, args.printer, request_id=args.request_id)
            elif args.command == "status":
                job = service.get_job(args.job_id, refresh=not args.no_refresh)
            else:
                job = service.cancel_job(args.job_id)
            data = job.to_dict()
            text = f"Job: {job.job_id}\nState: {job.state}\nRequest ID: {job.request_id}\nspooler ID: {job.native_job_id or 'not known'}"
            if job.replayed:
                text += "\nExisting request returned; nothing resubmitted."
            if job.error_message:
                text += "\n" + job.error_message
            if job.status_detail:
                text += "\n" + job.status_detail
            text += "\nPhysical printing is not confirmed by this result."
        print(json.dumps(data, ensure_ascii=False) if args.json else text)
        return 2 if args.command == "print" and not args.dry_run and data["state"] in {"failed", "submission_unknown"} else 0
    except PrintError as exc:
        print(json.dumps({"error": exc.to_dict()}) if args.json else f"Error [{exc.code}]: {exc.message}", file=sys.stderr)
        return 2
