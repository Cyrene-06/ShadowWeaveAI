"""Tests for Member C Phase 7: deterministic multi-track reviewer, issue tracking and 5 scenarios."""

from sw_ai.reviewer import audit_edl_version, track_issue_resolutions
from sw_ai.scenarios import FIVE_SCENARIOS, build_scenario_fixture
from sw_contracts.director import AudioTrackItem, EDLDocument, SubtitleTrackItem


def test_reviewer_reports_hard_errors_masking_not_applicable_and_tracks_resolutions():
    fixture = build_scenario_fixture("campus")
    clean_edl: EDLDocument = fixture["edl"]
    clean_report = audit_edl_version(
        clean_edl,
        edl_version=2,
        required_node_ids=["N1", "N2", "N3"],
        segment_quality_by_id={str(c.segment_id): 85.0 for c in clean_edl.video_tracks},
    )
    assert clean_report.passed is True
    assert clean_report.hard_error_count == 0
    assert "audio_masking" in clean_report.checked_scopes

    # Build a defective v1: missing required N3, loud BGM masking voiceover, overflowing subtitle.
    bad_payload = clean_edl.model_dump(mode="json")
    bad_payload["video_tracks"] = bad_payload["video_tracks"][:2]
    bad_payload["total_duration_sec"] = 8.0
    bad_payload["subtitle_tracks"] = [
        SubtitleTrackItem(
            id="sub-bad",
            narrative_node_id="N1",
            text="这是一条故意超过二十四个字符上限用于验证审片字幕超长告警的长字幕文本",
            start_sec=0.0,
            end_sec=9.5,
        ).model_dump(mode="json")
    ]
    bad_payload["audio_tracks"] = [
        AudioTrackItem(
            id="vo1",
            track_type="voiceover",
            narrative_node_id="N2",
            voiceover_text="欢迎来到校园活动现场",
            start_sec=4.0,
            end_sec=8.0,
            volume=1.0,
        ).model_dump(mode="json"),
        AudioTrackItem(
            id="bgm-loud", track_type="bgm", narrative_node_id=None, start_sec=0.0, end_sec=8.0, volume=0.95
        ).model_dump(mode="json"),
    ]
    bad_edl = EDLDocument.model_validate(bad_payload)
    v1_report = audit_edl_version(bad_edl, edl_version=1, required_node_ids=["N1", "N2", "N3"])
    assert v1_report.passed is False
    categories = {issue.category for issue in v1_report.issues}
    assert {"narrative", "subtitle", "audio_masking"} <= categories

    # Cross-version tracking leaves v1_report intact and shows resolved issues in v2.
    diff = track_issue_resolutions(v1_report, clean_report)
    assert "narrative:missing:N3" in diff["resolved_issues"]
    assert v1_report.hard_error_count >= 2

    # Empty audio/subtitles reported as not_applicable instead of silently passed.
    bare_payload = clean_edl.model_dump(mode="json")
    bare_payload["audio_tracks"] = []
    bare_payload["subtitle_tracks"] = []
    bare_report = audit_edl_version(EDLDocument.model_validate(bare_payload), edl_version=3)
    assert "audio_masking" in bare_report.not_applicable
    assert "subtitle" in bare_report.not_applicable


def test_all_five_scenarios_produce_valid_fixtures():
    assert set(FIVE_SCENARIOS) == {"campus", "travel", "family_friends", "vlog", "organization"}
    for key in FIVE_SCENARIOS:
        fx = build_scenario_fixture(key)
        edl: EDLDocument = fx["edl"]
        report = audit_edl_version(edl, edl_version=1, required_node_ids=["N1", "N2", "N3"])
        assert report.passed is True
        assert len(fx["segments"]) == 4
