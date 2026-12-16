"""Process a report using the same pipeline as the web app."""

import argparse
import json

from app.services.pipeline import PipelineService


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report")
    args = parser.parse_args()
    result = PipelineService().process_report_sync(args.report)
    if result["status"] == "failed":
        raise SystemExit(" ".join(result["errors"]))
    print(json.dumps(result["simplified_output"], indent=2))


if __name__ == "__main__":
    main()
