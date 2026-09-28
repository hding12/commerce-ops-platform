from dataclasses import replace

from commerce_ops.infrastructure.intake.production_ports import IntakeSubmissionPreparationAdapter
from test_intake_generic_adapter import _proposal


def test_legacy_generic_multi_style_identity_is_still_replayable():
    proposal = _proposal(adapter_version='0.1.0')
    first = proposal.styles[0]
    second = replace(first, style_id='style-other', name_es='Otro diseño',
                     variants=(replace(first.variants[0], variant_id='variant-other'),))
    legacy = replace(proposal, styles=(first, second))
    latest = replace(legacy, adapter_version='0.2.0')
    assert IntakeSubmissionPreparationAdapter._identity_rows(legacy, 'stable-mutation') == (
        IntakeSubmissionPreparationAdapter._identity_rows(latest, 'stable-mutation'))
