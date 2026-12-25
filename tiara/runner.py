from tiara.execution.reports import report_files
from tiara.execution.runner import ExecutionRunner


def iter_reports(run_dir):
    for _, report in report_files(run_dir):
        yield report


def load_latest_report(run_dir):
    return next(iter_reports(run_dir), None)


Runner = ExecutionRunner
