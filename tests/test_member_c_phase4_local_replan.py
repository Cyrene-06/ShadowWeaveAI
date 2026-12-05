"""Tests for Member C Phase 4: dependency propagation, lock protection, scope freeze and draft confirmation."""

from uuid import uuid4

import pytest
from sw_ai.local_replan import confirm_replan_draft, guarded_apply_replan, predict_edl_impact
from sw_contracts.director import EDLDocument, SubtitleTrackItem, VideoTrackItem
from sw_contracts.validation import RuleError


def _sample_edl_and_segments():
    s1, s2, s3, s_alt = [str(uuid4()) for _ in range(4)]
    a1, a2, a3, a_alt = [str(uuid4()) for _ in range(4)]
    edl = EDLDocument(
        total_duration_sec=12.0,
        resolution="1280x720",
        fps=30,
        video_tracks=[
            VideoTrackItem(
                clip_id="c1",
                narrative_node_id="N1",
                segment_id=s1,
                asset_id=a1,
                source_in=0.0,
                source_out=4.0,
                timeline_in=0.0,
                timeline_out=4.0,
                speed=1.0,
                transition_in="fade",
                reason="opening",
            ),
            VideoTrackItem(
                clip_id="c2",
                narrative_node_id="N2",
                segment_id=s2,
                asset_id=a2,
                source_in=0.0,
                source_out=4.0,
                timeline_in=4.0,
                timeline_out=8.0,
                speed=1.0,
                transition_in="cut",
                reason="interview",
            ),
            VideoTrackItem(
                clip_id="c3",
                narrative_node_id="N3",
                segment_id=s3,
                asset_id=a3,
                source_in=0.0,
                source_out=4.0,
                timeline_in=8.0,
                timeline_out=12.0,
                speed=1.0,
                transition_in="cut",
                reason="closing",
            ),
        ],
        audio_tracks=[],
        subtitle_tracks=[
            SubtitleTrackItem(id="sub1", narrative_node_id="N1", text="开场字幕", start_sec=0.0, end_sec=3.5),
            SubtitleTrackItem(id="sub2", narrative_node_id="N2", text="人物采访", start_sec=4.0, end_sec=7.5),
            SubtitleTrackItem(id="sub3", narrative_node_id="N3", text="收尾字幕", start_sec=8.0, end_sec=11.5),
        ],
    )
    segments = [
        {"id": s1, "asset_id": a1, "start_sec": 0.0, "end_sec": 4.0, "caption": "普通开场", "quality_score": 70},
        {"id": s2, "asset_id": a2, "start_sec": 0.0, "end_sec": 4.0, "caption": "采访镜头", "quality_score": 85},
        {"id": s3, "asset_id": a3, "start_sec": 0.0, "end_sec": 4.0, "caption": "收尾远景", "quality_score": 80},
        {
            "id": s_alt,
            "asset_id": a_alt,
            "start_sec": 0.0,
            "end_sec": 4.0,
            "caption": "电影感逆光光影大片开场",
            "quality_score": 95,
        },
    ]
    return edl, segments, str(s_alt)


def test_local_replan_replaces_opening_with_100_percent_lock_and_zero_out_of_scope_change():
    edl, segments, alt_id = _sample_edl_and_segments()
    draft = guarded_apply_replan(
        edl,
        base_version=1,
        new_version=2,
        instruction="把开头换成更有电影感的镜头",
        segments=segments,
        locked_node_ids=["N2", "N3"],
        approved_node_ids=["N1"],
    )
    assert draft.locked_protection_rate == 1.0
    assert draft.out_of_scope_change_rate == 0.0
    assert draft.actual_changed_nodes == ("N1",)
    assert str(draft.outcome.edl.video_tracks[0].segment_id) == alt_id
    assert draft.outcome.edl.video_tracks[1].segment_id == edl.video_tracks[1].segment_id
    assert draft.outcome.edl.video_tracks[2].segment_id == edl.video_tracks[2].segment_id

    ok = confirm_replan_draft(draft, current_head_version=1, expected_payload_hash=draft.payload_hash)
    assert ok["valid"] is True

    # Stale head version and tampered hash rejected.
    with pytest.raises(RuleError) as exc:
        confirm_replan_draft(draft, current_head_version=2, expected_payload_hash=draft.payload_hash)
    assert exc.value.code == "VERSION_CONFLICT"
    with pytest.raises(RuleError) as exc:
        confirm_replan_draft(draft, current_head_version=1, expected_payload_hash="0" * 64)
    assert exc.value.code == "INVALID_ARGUMENT"


def test_locked_dependency_propagation_cycle_and_ambiguous_prompt_guards():
    edl, segments, _ = _sample_edl_and_segments()

    # Cycle in dependency DAG rejected.
    with pytest.raises(RuleError) as exc:
        predict_edl_impact(edl, instruction="把开头换镜头", explicit_dependencies={"N1": ["N2"], "N2": ["N1"]})
    assert exc.value.code == "INVALID_TIMELINE"

    # Dependency N2 depends on N1 -> editing N1 propagates to locked N2 -> blocked!
    preview = predict_edl_impact(
        edl,
        instruction="把开头换成更有电影感的镜头",
        locked_node_ids=["N2"],
        explicit_dependencies={"N2": ["N1"]},
    )
    assert preview.severity == "blocked"
    assert preview.locked_conflicts == ("N2",)
    assert preview.propagation_paths["N2"] == ("N1", "N2")

    with pytest.raises(RuleError) as exc:
        guarded_apply_replan(
            edl,
            base_version=1,
            new_version=2,
            instruction="把开头换成更有电影感的镜头",
            segments=segments,
            locked_node_ids=["N2"],
            explicit_dependencies={"N2": ["N1"]},
        )
    assert exc.value.code == "LOCKED_CONTENT_CHANGED"

    # Ambiguous global prompt without explicit target requires confirmation.
    with pytest.raises(RuleError) as exc:
        guarded_apply_replan(
            edl,
            base_version=1,
            new_version=2,
            instruction="整体更温暖一点",
            segments=segments,
        )
    assert exc.value.code == "SCOPE_APPROVAL_REQUIRED"
