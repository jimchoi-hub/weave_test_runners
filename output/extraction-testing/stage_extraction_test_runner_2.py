"""Exercise the StageUpdater handoff with the nullable ExtractedData contract."""

from evaluate import main as evaluate_stage
from run import ROOT, finish_stage_result


SCHEMA = ROOT / "stage_extracted_data_2.schema.json"
CASES = ROOT / "cases" / "creator-profile-scenarios.yaml"


def finish_stage_handoff(raw, finish):
    return finish_stage_result(raw, finish, SCHEMA, report_all_missing=True, include_descriptions=False,
                               version_as_text=True)


def main():
    return evaluate_stage(
        finalize=finish_stage_handoff,
        report_all_missing=True,
        include_descriptions=False,
        version_as_text=True,
        default_cases=CASES,
        description="Test creator-profile stage extraction with the nullable ExtractedData contract.",
    )


if __name__ == "__main__":
    raise SystemExit(main())
