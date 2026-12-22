"""The Character panel's dossier cards: summary, icons, spells, and the About fold."""

from __future__ import annotations

from collections.abc import Callable

from fastapi import FastAPI
from fastapi.testclient import TestClient

from cygnusloom.rules import dnd_srd_2024
from tests.factories import (
    create_campaign_direct,
    create_character_direct,
    signed_in_client,
)

from .test_dnd_srd import _prepared_wizard, _wizard_fields
from .test_hordes import _campaign as _hordes_campaign


def _character_panel(page: str) -> str:
    return page.partition('id="panel-character"')[2].partition('id="panel-inventory"')[0]


def test_the_character_sheet_reads_as_a_dossier(
    app: FastAPI, client_factory: Callable[[], TestClient]
) -> None:
    client, campaign_id, ctx = _prepared_wizard(app, client_factory)
    dnd_srd_2024.prepare_spells("Wren", ["magic-missile"], ctx)

    panel = _character_panel(client.get(f"/campaigns/{campaign_id}").text)

    assert 'class="sheet-dossier"' in panel
    assert 'class="sheet-summary"' in panel
    assert 'class="sheet-vital sheet-hp"' in panel
    assert 'class="sheet-vital sheet-ac"' in panel
    assert 'class="sheet-stats"' in panel
    assert '<p class="sheet-role-line">' in panel and "Elf Wizard" in panel
    assert "<h3>Skills &amp; tools</h3>" in panel
    assert "<h3>Resources</h3>" in panel
    assert "<h3>Spells</h3>" in panel
    assert "<h3>Actions &amp; features</h3>" in panel
    assert "<h3>Passive features</h3>" in panel
    assert 'class="sheet-skill-card"' in panel and 'class="sheet-icon-tile is-xs"' in panel
    assert 'class="sheet-prepared-badge">prepared</span>' in panel
    assert "sheet-spell-card is-unprepared" in panel
    # Wren has two first-level slots, drawn as filled pips in the level header.
    assert '<span class="sheet-slot-pips" aria-hidden="true"><i></i><i></i></span>' in panel


def test_appearance_and_biography_fold_into_about_instead_of_trait_pills(
    client_factory: Callable[[], TestClient],
) -> None:
    client = signed_in_client(client_factory)
    campaign_id = create_campaign_direct(
        client, world_template="testhollow", rule_set="dnd-srd-2024"
    )
    appearance = "A patched green coat and a rope belt."
    biography = "Raised by lighthouse keepers on a windy coast."
    create_character_direct(
        client,
        campaign_id,
        name="Wren",
        fields={
            **_wizard_fields(),
            "field-appearance": appearance,
            "field-biography": biography,
        },
    )

    panel = _character_panel(client.get(f"/campaigns/{campaign_id}").text)
    traits = panel[panel.index('class="sheet-traits"') : panel.index('class="sheet-stats"')]
    about = panel[panel.index('class="sheet-about-card"') :]

    assert "Elf Wizard" in panel
    assert '<span class="sheet-trait-label">Background</span><strong>Sage</strong>' in traits
    assert appearance not in traits and biography not in traits
    assert f"<strong>Appearance:</strong> {appearance}" in about
    assert f"<strong>Biography:</strong> {biography}" in about


def test_the_harm_track_and_flavor_text_use_the_same_summary_and_about_cards(
    client_factory: Callable[[], TestClient],
) -> None:
    client, campaign_id, _tools = _hordes_campaign(client_factory)

    panel = _character_panel(client.get(f"/campaigns/{campaign_id}").text)
    about_at = panel.index('class="sheet-about-card"')
    before_about = panel[:about_at]
    about = panel[about_at:]

    assert 'class="sheet-vital sheet-harm"' in panel
    assert 'aria-label="Harm ' in panel and 'class="track"' in panel
    assert "Mud on the boots and a sheriff&#39;s badge in the pocket." not in before_about
    assert "Mud on the boots and a sheriff&#39;s badge in the pocket." in about
