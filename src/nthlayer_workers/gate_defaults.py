"""Gate defaults with no imports, so the CLI can name them in its help
without loading the evaluator [opensrm-bx71]."""

#: How old the newest reading may be before it stops counting as evidence:
#: three default collect intervals (60 s) [opensrm-ju45, decisions/fail-closed.md].
DEFAULT_MAX_EVIDENCE_AGE_SECONDS = 180.0

#: How many slo_status readings the gate fetches and looks at: core's
#: LIMIT_CAP, the most one page holds. Stale detection covers only these, the
#: newest; an SLO whose last reading is older than all of them is neither named
#: stale nor counted, and the gate decides on the rest. When the page is full
#: the gate's output has ``readings_since``, the oldest reading's time.
GATE_ASSESSMENT_FETCH_LIMIT = 1000
