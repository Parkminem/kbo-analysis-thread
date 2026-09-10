"""Shared report labels for V2 shadow-only guardrail reasons."""

from __future__ import annotations

from types import MappingProxyType


STARTER_SURVIVAL_UNCERTAINTY_REASON = "starter_survival_uncertainty_gate"
WEAK_UNDER_LATE_BULLPEN_TAIL_REASON = "weak_under_late_bullpen_tail_risk"
FIRST_FIVE_TOTAL_CALIBRATION_PENDING_REASON = (
    "first_five_total_calibration_pending"
)
RUN_CONVERSION_SUPPORT_ARTIFACT_UNAVAILABLE_REASON = (
    "run_conversion_support_artifact_unavailable"
)

SHADOW_GUARDRAIL_REASON_LABELS = MappingProxyType(
    {
        STARTER_SURVIVAL_UNCERTAINTY_REASON: (
            "선발 생존 우위가 불확실해 우선순위 제외"
        ),
        WEAK_UNDER_LATE_BULLPEN_TAIL_REASON: (
            "후반 불펜 꼬리 위험과 근소한 언더가 겹쳐 우선순위 제외"
        ),
        FIRST_FIVE_TOTAL_CALIBRATION_PENDING_REASON: (
            "5이닝 득점 교정 검증 중이라 통합 우선순위 제외"
        ),
        RUN_CONVERSION_SUPPORT_ARTIFACT_UNAVAILABLE_REASON: (
            "득점 전환 교정 근거가 없어 우선순위 제외"
        ),
    }
)


def shadow_guardrail_reason_label(reason):
    """Return the approved Korean label for a shadow-only reason."""

    return SHADOW_GUARDRAIL_REASON_LABELS.get(reason)
