(() => {
  const form = document.querySelector(".creation-form");
  const templateRadios = [...document.querySelectorAll("input[type=radio][data-template-select]")];
  const templateChoicesByKind = new Map();
  for (const radio of templateRadios) {
    const choices = templateChoicesByKind.get(radio.dataset.templateSelect) ?? [];
    choices.push(radio);
    templateChoicesByKind.set(radio.dataset.templateSelect, choices);
  }
  // The order the panels appear in the page. A later kind is downstream of an earlier one, so
  // changing an earlier choice may clear a later one, but not the other way around.
  const panelKindOrder = new Map();
  for (const radio of templateRadios) {
    const kind = radio.dataset.templateSelect;
    if (!panelKindOrder.has(kind)) panelKindOrder.set(kind, panelKindOrder.size);
  }

  // Only the tables of the chosen template are shown. A table from another template is also
  // cleared, so a stale hidden choice cannot drive restriction or tag logic later.
  const revealTables = (kind) => {
    const chosen = templateRadios.find(
      (radio) => radio.checked && radio.dataset.templateSelect === kind,
    );
    for (const group of document.querySelectorAll("[data-template-group]")) {
      if (group.dataset.templateGroup !== kind) continue;
      const shown = Boolean(chosen) && group.dataset.template === chosen.value;
      group.hidden = !shown;
      if (shown) continue;
      for (const radio of group.querySelectorAll('input[type="radio"]:checked')) {
        radio.checked = false;
        refreshSummary(radio.name);
      }
    }
  };

  const refreshSummary = (name) => {
    const output = [...document.querySelectorAll("[data-summary-for]")].find(
      (item) => item.dataset.summaryFor === name,
    );
    if (!output) return;
    const chosen = [...document.querySelectorAll('input[type="radio"]')].find(
      (radio) => radio.name === name && radio.checked,
    );
    output.textContent = chosen ? chosen.dataset.title : "Not chosen";
    output.classList.toggle("is-chosen", Boolean(chosen));
    const icon = [...document.querySelectorAll("[data-choice-icon-for]")].find(
      (item) => item.dataset.choiceIconFor === name,
    );
    if (icon) {
      const source = chosen?.dataset.icon || "";
      if (source) icon.src = source;
      else icon.removeAttribute("src");
      icon.hidden = !source;
    }
    const detail = [...document.querySelectorAll("[data-summary-detail-for]")].find(
      (item) => item.dataset.summaryDetailFor === name,
    );
    if (detail) {
      detail.textContent = chosen
        ? chosen.dataset.summary || chosen.closest("label.choice")?.querySelector(".choice-detail")?.textContent || ""
        : "";
    }
  };

  const selectedTemplates = () => {
    const selected = new Map();
    for (const radio of templateRadios) {
      if (radio.checked) selected.set(radio.dataset.templateSelect, radio);
    }
    return selected;
  };

  // A template may fix some of the choices its granted features ask for, such as a background
  // that grants Magic Initiate with a particular spell list. The fixed values are keyed
  // `feature:pick`, and the source template names them in the hint beside the choice.
  const selectedFeatureDefaults = () => {
    const defaults = new Map();
    for (const radio of document.querySelectorAll("input[data-template-select]:checked")) {
      let entries = {};
      try {
        entries = JSON.parse(radio.dataset.featureChoiceDefaults || "{}");
      } catch {
        entries = {};
      }
      for (const [featureId, picks] of Object.entries(entries)) {
        for (const [pickId, values] of Object.entries(picks)) {
          const key = `${featureId}:${pickId}`;
          const found = defaults.get(key) ?? {
            values: new Set(),
            source: radio.dataset.title || "This choice",
          };
          for (const value of values) found.values.add(value);
          defaults.set(key, found);
        }
      }
    }
    return defaults;
  };

  // Picks use a native select for form submission and for the constraint logic, and a custom
  // summary and dialog for reading the options. The dialog is built from the select so the two
  // can never disagree about the offered values.
  const pickControls = [...document.querySelectorAll("[data-pick-control]")];
  const pickControlsByName = new Map(
    pickControls.map((control) => [control.dataset.pickControl, control]),
  );

  const pickSelect = (control) => control.querySelector("select[data-pick-source]");
  const pickDetail = (option) => option?.dataset.detail || option?.dataset.description || "";
  const pickEmptyLabel = (control) => control.dataset.pickEmpty || "Roll one";

  const buildPickDialog = (control) => {
    const select = pickSelect(control);
    const dialog = document.getElementById(`pick-dialog-${control.dataset.pickControl}`);
    const container = dialog?.querySelector("[data-pick-options]");
    if (!select || !container) return;
    container.replaceChildren();
    let group = null;
    const openGroup = (title, tag = "") => {
      const section = document.createElement("div");
      section.className = "pick-group";
      section.dataset.tag = tag;
      if (title) {
        const heading = document.createElement("p");
        heading.className = "pick-group-title";
        heading.textContent = title;
        section.append(heading);
      }
      container.append(section);
      group = section;
      return section;
    };
    const addOption = (option) => {
      if (!option.value || !group) return;
      const button = document.createElement("button");
      button.type = "button";
      button.className = "choice pick-option";
      button.dataset.value = option.value;
      button.dataset.title = option.dataset.title || option.textContent;
      button.dataset.detail = pickDetail(option);
      button.hidden = option.hidden;
      const iconPath = option.dataset.icon;
      if (iconPath) {
        const icon = document.createElement("img");
        icon.className = "pick-icon";
        icon.src = iconPath;
        icon.alt = "";
        button.append(icon);
      }
      const body = document.createElement("span");
      body.className = "pick-body";
      const title = document.createElement("span");
      title.className = "pick-title";
      title.textContent = button.dataset.title;
      body.append(title);
      if (button.dataset.detail) {
        const detail = document.createElement("span");
        detail.className = "muted choice-detail";
        detail.textContent = button.dataset.detail;
        body.append(detail);
      }
      const rank = option.dataset.rank;
      if (rank && rank !== "0") {
        const badge = document.createElement("span");
        badge.className = "tag";
        badge.textContent = `Rank ${rank}`;
        body.append(badge);
      }
      button.append(body);
      group.append(button);
    };
    for (const child of select.children) {
      if (child instanceof HTMLOptGroupElement) {
        openGroup(child.label, child.dataset.tag || "");
        for (const option of child.querySelectorAll("option")) addOption(option);
      } else if (child instanceof HTMLOptionElement) {
        if (!group) openGroup("");
        addOption(child);
      }
    }
  };

  const filterPickOptions = (dialog) => {
    const query = dialog.querySelector("[data-pick-search]")?.value.trim().toLowerCase() ?? "";
    for (const group of dialog.querySelectorAll(".pick-group")) {
      let offered = false;
      for (const button of group.querySelectorAll(".pick-option")) {
        const matches = !query || button.textContent.toLowerCase().includes(query);
        button.hidden = !matches || button.dataset.unavailable === "1";
        if (matches && !button.disabled) offered = true;
      }
      group.hidden = !offered;
    }
  };

  const filterChoiceOptions = (dialog) => {
    const query = dialog.querySelector("[data-choice-search]")?.value.trim().toLowerCase() ?? "";
    for (const choice of dialog.querySelectorAll(".choice-list .choice")) {
      choice.classList.toggle(
        "search-hidden",
        Boolean(query) && !choice.textContent.toLowerCase().includes(query),
      );
    }
  };

  const syncPickControl = (control) => {
    const select = pickSelect(control);
    if (!select) return;
    const option = select.selectedOptions[0];
    const summary = control.querySelector("[data-pick-summary-for]");
    if (summary) {
      summary.textContent = option?.value
        ? option.dataset.title || option.textContent
        : pickEmptyLabel(control);
      summary.classList.toggle("is-chosen", Boolean(option?.value));
    }
    const detail = control.querySelector("[data-pick-detail-for]");
    if (detail) detail.textContent = option?.value ? pickDetail(option) : "";
    const icon = control.querySelector("[data-pick-icon-for]");
    if (icon) {
      const source = option?.value ? option.dataset.icon || "" : "";
      if (source) icon.src = source;
      else icon.removeAttribute("src");
      icon.hidden = !source;
    }
    const dialog = document.getElementById(`pick-dialog-${control.dataset.pickControl}`);
    if (!dialog) return;
    for (const button of dialog.querySelectorAll(".pick-option")) {
      const source = [...select.options].find((item) => item.value === button.dataset.value);
      button.dataset.unavailable = !source || source.hidden ? "1" : "";
      button.disabled = !source || source.disabled;
      button.hidden = button.dataset.unavailable === "1";
      button.classList.toggle("is-selected", button.dataset.value === select.value);
    }
    filterPickOptions(dialog);
  };

  const syncPickControls = () => {
    for (const control of pickControls) syncPickControl(control);
  };

  // The campaign and compendium pages regroup or filter their options when the chosen rule set
  // changes. Rebuilding keeps each dialog in step with its select.
  window.cygnusPicks = {
    rebuild() {
      for (const control of pickControls) {
        buildPickDialog(control);
        syncPickControl(control);
      }
    },
  };

  const syncReplacementDetails = () => {
    for (const row of document.querySelectorAll("[data-replacement-row]")) {
      const select = row.querySelector("select");
      const detail = row.querySelector("[data-replacement-detail]");
      if (select && detail) detail.textContent = pickDetail(select.selectedOptions[0]);
      const icon = row.querySelector("[data-replacement-icon]");
      if (icon) {
        const source = select?.selectedOptions[0]?.dataset.icon || "";
        if (source) icon.src = source;
        else icon.removeAttribute("src");
        icon.hidden = !source;
      }
    }
  };

  const choosePickValue = (control, value) => {
    const select = pickSelect(control);
    if (!select) return;
    select.value = value;
    select.dispatchEvent(new Event("change", { bubbles: true }));
  };

  const openPickDialog = (control) => {
    const dialog = document.getElementById(`pick-dialog-${control.dataset.pickControl}`);
    if (!dialog || dialog.open) return;
    const search = dialog.querySelector("[data-pick-search]");
    if (search) search.value = "";
    syncPickControl(control);
    dialog.showModal();
    dialog.querySelector(".pick-option.is-selected:not([hidden])")?.scrollIntoView({ block: "nearest" });
    search?.focus();
  };

  const templateData = (radio, name, fallback) => {
    const value = radio.closest("label.choice")?.dataset[name];
    return value ? JSON.parse(value) : fallback;
  };

  const activeRequirements = (selected) =>
    [...selected.values()].flatMap((radio) =>
      templateData(radio, "templateRequirements", []),
    );

  const choiceKey = (radio) => radio.dataset.choiceKey || radio.value;

  const hasFeasibleCompletion = (initial, blockedKinds = new Set()) => {
    const memo = new Map();
    const search = (selected) => {
      const key = JSON.stringify(
        [...selected]
          .map(([kind, radio]) => [kind, radio.value])
          .sort(([left], [right]) => left.localeCompare(right)),
      );
      if (memo.has(key)) return memo.get(key);

      let pending = null;
      for (const radio of selected.values()) {
        const restrictions = templateData(radio, "compatibleWith", {});
        for (const [kind, allowed] of Object.entries(restrictions)) {
          const gate = selected.get(kind);
          if (gate) {
            if (!allowed.includes(gate.value)) {
              memo.set(key, false);
              return false;
            }
            continue;
          }
          if (blockedKinds.has(kind)) {
            memo.set(key, false);
            return false;
          }
          pending = {
            kind,
            choices: (templateChoicesByKind.get(kind) ?? []).filter((choice) =>
              allowed.includes(choice.value),
            ),
          };
          break;
        }
        if (pending) break;

        for (const requirement of templateData(radio, "templateRequirements", [])) {
          const chosen = requirement.kinds
            .map((kind) => selected.get(kind))
            .filter((choice) => choice !== undefined);
          const keys = chosen.map(choiceKey);
          if (requirement.distinct && new Set(keys).size !== keys.length) {
            memo.set(key, false);
            return false;
          }
          const kind = requirement.kinds.find((requiredKind) => !selected.has(requiredKind));
          if (!kind) continue;
          if (blockedKinds.has(kind)) {
            memo.set(key, false);
            return false;
          }
          const duplicateKeys = requirement.distinct ? new Set(keys) : null;
          pending = {
            kind,
            choices: (templateChoicesByKind.get(kind) ?? []).filter(
              (choice) => !duplicateKeys || !duplicateKeys.has(choiceKey(choice)),
            ),
          };
          break;
        }
        if (pending) break;
      }

      if (!pending) {
        memo.set(key, true);
        return true;
      }
      for (const choice of pending.choices) {
        const next = new Map(selected);
        next.set(pending.kind, choice);
        if (search(next)) {
          memo.set(key, true);
          return true;
        }
      }
      memo.set(key, false);
      return false;
    };
    return search(new Map(initial));
  };

  const compatible = (radio, selected) => {
    const kind = radio.dataset.templateSelect;
    const candidateIndex = panelKindOrder.get(kind) ?? 0;
    const downstream = (otherKind) =>
      (panelKindOrder.get(otherKind) ?? 0) > candidateIndex;
    const assignment = new Map(selected);
    // A candidate may replace the selections it gates (later kinds), but never its own gates
    // (earlier kinds). That keeps an irrelevant tradition hidden while the chosen class rules
    // it out, while still letting a class2 choice replace a tradition chosen before it.
    for (const [gateKind, allowed] of Object.entries(
      templateData(radio, "compatibleWith", {}),
    )) {
      const gate = assignment.get(gateKind);
      if (gate && downstream(gateKind) && !allowed.includes(gate.value)) {
        assignment.delete(gateKind);
      }
    }
    for (const requirement of templateData(radio, "templateRequirements", [])) {
      const shared = requirement.kinds
        .map((requiredKind) => assignment.get(requiredKind))
        .find(
          (other) =>
            other &&
            other !== radio &&
            downstream(other.dataset.templateSelect) &&
            requirement.distinct &&
            choiceKey(other) === choiceKey(radio),
        );
      if (shared) assignment.delete(shared.dataset.templateSelect);
    }
    assignment.delete(kind);
    assignment.set(kind, radio);
    for (const other of [...assignment.values()]) {
      const otherKind = other.dataset.templateSelect;
      if (otherKind === kind || !downstream(otherKind)) continue;
      const gates = templateData(other, "compatibleWith", {});
      if (kind in gates && !gates[kind].includes(radio.value)) {
        assignment.delete(otherKind);
        continue;
      }
      const conflict = templateData(other, "templateRequirements", []).some(
        (requirement) =>
          requirement.kinds.includes(kind) &&
          requirement.distinct &&
          choiceKey(other) === choiceKey(radio),
      );
      if (conflict) assignment.delete(otherKind);
    }
    return hasFeasibleCompletion(assignment);
  };

  // A feature that asks for a skill, attribute, or free text shows its panel only while the
  // player has it: selected as a feature pick, or granted by a chosen template. Disabled
  // controls are not submitted, so a hidden panel cannot send a stale choice for a feature the
  // player did not take.
  function syncFeatureChoicePanels() {
    const chosen = new Set(
      [...document.querySelectorAll("select[data-feature-choice]")]
        .map((select) => select.value)
        .filter(Boolean),
    );
    for (const radio of document.querySelectorAll("input[data-template-select]:checked")) {
      let granted = [];
      try {
        granted = JSON.parse(radio.dataset.featureGrants || "[]");
      } catch {
        granted = [];
      }
      for (const feature of granted) chosen.add(feature);
    }
    for (const panel of document.querySelectorAll("[data-feature-choice-for]")) {
      if (panel.hasAttribute("data-granted-choice")) {
        // A level can grant a feature that asks for a choice; its panel is shown on the
        // advancement page even though no pick selected the feature.
        panel.hidden = false;
        for (const control of panel.querySelectorAll("select, input")) control.disabled = false;
        continue;
      }
      const shown = chosen.has(panel.dataset.featureChoiceFor);
      panel.hidden = !shown;
      for (const control of panel.querySelectorAll("select, input")) {
        control.disabled = !shown;
      }
    }
    // The whole Feature choices panel is left out until a feature that asks for a choice is
    // taken, so a fresh form does not show an empty section.
    for (const section of document.querySelectorAll("[data-feature-choice-section]")) {
      section.hidden = ![
        ...section.querySelectorAll("[data-feature-choice-for]"),
      ].some((panel) => !panel.hidden);
    }
    for (const category of document.querySelectorAll("[data-feature-choice-category]")) {
      category.hidden = ![
        ...category.querySelectorAll("[data-feature-choice-for]"),
      ].some((panel) => !panel.hidden);
    }
    refreshFeatureChoices();
  }

  // An ability-score pattern uses only as many slots as its amounts: a +2/+1 pattern uses two
  // of the three ability picks. A hidden slot is cleared and disabled, so it is not submitted.
  const featureChoiceFieldSelect = (field) => field.querySelector("select[data-pick-source]");
  const featureChoiceFields = (panel, group) => [
    ...panel.querySelectorAll(`[data-pick-field][data-pick-group="${group}"]`),
  ];
  const refreshFeatureChoicePatterns = (panel) => {
    for (const patternField of panel.querySelectorAll("[data-pick-field][data-pattern-source]")) {
      const pattern = featureChoiceFieldSelect(patternField);
      const count = Number(pattern?.selectedOptions[0]?.dataset.count || 0);
      for (const field of featureChoiceFields(panel, patternField.dataset.pickGroup)) {
        if (field.dataset.slot === "-1") continue;
        const select = featureChoiceFieldSelect(field);
        if (!select) continue;
        const hidden = Number(field.dataset.slot) >= count;
        field.hidden = hidden;
        if (hidden) select.value = "";
        select.disabled = hidden || Boolean(panel.hidden);
      }
    }
  };

  // A pick may offer only the options in the groups another pick chose, such as spells from the
  // spell list a Magic Initiate chose. Two picks of one group cannot take the same option. A
  // value a chosen template fixes is preselected and cannot be changed to anything else.
  const refreshFeatureChoiceOptions = (panel) => {
    const featureId = panel.dataset.featureChoiceFor;
    const fixed = selectedFeatureDefaults();
    for (const field of panel.querySelectorAll("[data-pick-field][data-pick-group]")) {
      if (field.hasAttribute("data-pattern-source")) continue;
      const select = featureChoiceFieldSelect(field);
      if (!select) continue;
      const sourceId = field.dataset.groupsFrom;
      let allowed = null;
      if (sourceId) {
        allowed = new Set();
        for (const source of featureChoiceFields(panel, `${featureId}-${sourceId}`)) {
          const value = featureChoiceFieldSelect(source)?.value;
          if (value) allowed.add(value);
        }
        const hint = field.querySelector("[data-source-hint]");
        if (hint) hint.hidden = allowed.size > 0;
      }
      const pickId = field.dataset.pickGroup.startsWith(`${featureId}-`)
        ? field.dataset.pickGroup.slice(featureId.length + 1)
        : "";
      const locked = fixed.get(`${featureId}:${pickId}`);
      const fixedHint = field.querySelector("[data-fixed-hint]");
      if (fixedHint) {
        fixedHint.hidden = !locked;
        if (locked) fixedHint.textContent = `${locked.source} fixes this choice.`;
      }
      if (locked && locked.values.size) {
        const values = [...locked.values];
        const slot = Number(field.dataset.slot) || 0;
        const wanted = values[Math.min(slot, values.length - 1)];
        if (!select.value || !locked.values.has(select.value)) select.value = wanted;
      }
      const taken = new Set();
      for (const other of featureChoiceFields(panel, field.dataset.pickGroup)) {
        if (other !== field) {
          const value = featureChoiceFieldSelect(other)?.value;
          if (value) taken.add(value);
        }
      }
      for (const option of select.options) {
        if (!option.value) continue;
        const groups = (option.dataset.groups || "").split(",").filter(Boolean);
        const fits = (!allowed || groups.some((value) => allowed.has(value))) &&
          (!locked || locked.values.has(option.value));
        option.hidden = !fits;
        option.disabled = !fits || taken.has(option.value);
      }
      if (select.selectedOptions[0]?.disabled) select.value = "";
    }
    syncPickControls();
  };

  const refreshFeatureChoices = () => {
    for (const panel of document.querySelectorAll("[data-feature-choice-for]")) {
      refreshFeatureChoicePatterns(panel);
      refreshFeatureChoiceOptions(panel);
    }
    syncPickControls();
  };

  const clearTemplateChoice = (radio) => {
    radio.checked = false;
    refreshSummary(radio.name);
    if (radio.dataset.templateSelect) revealTables(radio.dataset.templateSelect);
  };

  const refreshTemplateChoices = (changedRadio = null) => {
    let anyCleared = false;
    for (let pass = 0; pass <= templateRadios.length; pass++) {
      let cleared = false;
      const selectedAtStart = selectedTemplates();
      const changedKind = changedRadio?.dataset.templateSelect;
      const ordered =
        changedKind && selectedAtStart.get(changedKind) === changedRadio
          ? [
              changedRadio,
              ...[...selectedAtStart.values()].filter((radio) => radio !== changedRadio),
            ]
          : [...selectedAtStart.values()];
      const blockedKinds = new Set();
      if (changedRadio && !changedKind && changedRadio.value === "") {
        const panel = changedRadio.closest('[data-choice-panel^="template-"]');
        if (panel) {
          blockedKinds.add(panel.dataset.choicePanel.slice("template-".length));
        }
      }
      const feasible = new Map();
      for (const radio of ordered) {
        const assignment = new Map(feasible);
        assignment.set(radio.dataset.templateSelect, radio);
        if (hasFeasibleCompletion(assignment, blockedKinds)) {
          feasible.set(radio.dataset.templateSelect, radio);
        } else {
          clearTemplateChoice(radio);
          cleared = true;
          anyCleared = true;
        }
      }

      let selected = selectedTemplates();
      for (const requirement of activeRequirements(selected)) {
        if (!requirement.distinct) continue;
        const byKey = new Map();
        for (const kind of requirement.kinds) {
          const radio = selected.get(kind);
          if (!radio) continue;
          const key = choiceKey(radio);
          const matches = byKey.get(key) ?? [];
          matches.push(radio);
          byKey.set(key, matches);
        }
        for (const matches of byKey.values()) {
          if (matches.length < 2) continue;
          const keep = matches.includes(changedRadio) ? changedRadio : matches[0];
          for (const radio of matches) {
            if (radio === keep) continue;
            clearTemplateChoice(radio);
            cleared = true;
            anyCleared = true;
          }
        }
        if (cleared) selected = selectedTemplates();
      }

      if (!cleared) break;
    }

    const selected = selectedTemplates();
    const requirements = activeRequirements(selected);
    const requiredKinds = new Set(requirements.flatMap((requirement) => requirement.kinds));
    for (const radio of selected.values()) {
      for (const kind of Object.keys(templateData(radio, "compatibleWith", {}))) {
        requiredKinds.add(kind);
      }
    }
    const panels = [...document.querySelectorAll('[data-choice-panel^="template-"]')];

    for (const panel of panels) {
      const kind = panel.dataset.choicePanel.slice("template-".length);
      const required = requiredKinds.has(kind);
      panel.dataset.required = String(required);

      const none = panel.querySelector('input[type="radio"][value=""]');
      if (none) {
        none.closest("label.choice").hidden = required;
        if (required && none.checked) {
          clearTemplateChoice(none);
          anyCleared = true;
        }
      }

      let offered = Boolean(none && !required);
      for (const radio of templateRadios) {
        if (radio.dataset.templateSelect !== kind) continue;
        const duplicate = requirements.some(
          (requirement) =>
            requirement.distinct &&
            requirement.kinds.includes(kind) &&
            requirement.kinds.some((otherKind) => {
              const other = selected.get(otherKind);
              return otherKind !== kind && other && choiceKey(other) === choiceKey(radio);
            }),
        );
        const allowed = compatible(radio, selected) && !duplicate;
        radio.closest("label.choice").hidden = !allowed;
        if (!allowed && radio.checked) {
          clearTemplateChoice(radio);
          anyCleared = true;
        }
        if (allowed) offered = true;
      }
      panel.hidden = !offered;
    }
    syncFeatureChoicePanels();
    return anyCleared;
  };

  // Firefox can restore radio state on reload, so summaries are rebuilt from the DOM at load.
  for (const output of document.querySelectorAll("[data-summary-for]")) {
    refreshSummary(output.dataset.summaryFor);
  }
  const kinds = new Set(
    [...document.querySelectorAll("[data-template-select]")].map((radio) => radio.dataset.templateSelect),
  );
  for (const kind of kinds) revealTables(kind);
  refreshTemplateChoices();
  for (const control of pickControls) buildPickDialog(control);
  syncPickControls();
  syncReplacementDetails();

  // Tagged feature picks offer only the group matching the selected field.
  const refreshTaggedPicks = () => {
    for (const fieldset of document.querySelectorAll("[data-tag-field]")) {
      const selectedTag = document.querySelector(`input[type="radio"][name="${fieldset.dataset.tagField}"]:checked`);
      const skipped = selectedTag !== null && JSON.parse(fieldset.dataset.skipTags || "[]").includes(selectedTag.value);
      const groups = [...fieldset.querySelectorAll("optgroup")];
      const offeredTag = !skipped && selectedTag !== null &&
        groups.some((group) => group.dataset.tag === selectedTag.value && group.querySelector("option"));
      fieldset.hidden = !offeredTag;
      fieldset.disabled = !offeredTag;
      for (const group of groups) {
        const offered = offeredTag && group.dataset.tag === selectedTag.value;
        group.hidden = !offered;
        for (const option of group.children) option.disabled = !offered;
      }
      for (const select of fieldset.querySelectorAll("select")) {
        if (!offeredTag || select.selectedOptions[0]?.disabled) select.value = "";
      }
    }
    syncPickControls();
  };
  const refreshSkillPickOptions = () => {
    if (!form?.hasAttribute("data-skill-first-level")) return;
    const firstLevel = Number(form.dataset.skillFirstLevel);
    const creationMaximum = Number(form.dataset.skillCreationMaximum);
    if (!Number.isFinite(firstLevel) || !Number.isFinite(creationMaximum)) return;

    const increments = new Map();
    for (const radio of selectedTemplates().values()) {
      const tables = [...document.querySelectorAll("[data-template-group]")].find(
        (group) =>
          group.dataset.templateGroup === radio.dataset.templateSelect &&
          group.dataset.template === radio.value,
      );
      if (!tables) continue;
      const grants = JSON.parse(tables.dataset.skillGrants || "{}");
      for (const [skill, amount] of Object.entries(grants)) {
        increments.set(skill, (increments.get(skill) ?? 0) + Number(amount));
      }
    }

    for (const fieldset of document.querySelectorAll('[data-pick-kind="skill"]')) {
      if (fieldset.closest("[hidden]")) {
        for (const select of fieldset.querySelectorAll("select")) select.value = "";
        continue;
      }
      const maximum = Number(fieldset.dataset.pickMaxLevel);
      for (const select of fieldset.querySelectorAll("select")) {
        for (const option of select.options) {
          if (!option.value) {
            option.disabled = false;
            continue;
          }
          const count = increments.get(option.value) ?? 0;
          const level = Math.min(creationMaximum, firstLevel + count - 1);
          option.disabled = count > 0 && level >= maximum;
        }
        if (select.selectedOptions[0]?.disabled) select.value = "";
        if (select.value) {
          increments.set(select.value, (increments.get(select.value) ?? 0) + 1);
        }
      }
    }
    syncPickControls();
  };
  // A pick may take its allowed tags from an earlier pick, such as spells from chosen subjects.
  const featureTagsFrom = (fieldset) => {
    const sourceId = fieldset.dataset.tagsFrom;
    if (!sourceId) return null;
    const source = [...document.querySelectorAll(`[data-pick-selects="${sourceId}"]`)].find(
      (item) => !item.closest("[hidden]"),
    );
    const tags = new Set();
    if (source) {
      for (const select of source.querySelectorAll("select")) {
        const tag = select.selectedOptions[0]?.dataset.featureTag;
        if (tag) tags.add(tag);
      }
    }
    return tags;
  };
  const refreshFeatureSourceHints = () => {
    for (const fieldset of document.querySelectorAll("[data-tags-from]")) {
      const hint = fieldset.querySelector("[data-feature-source-hint]");
      if (hint) hint.hidden = featureTagsFrom(fieldset).size > 0;
    }
  };
  const refreshFeaturePickOptions = () => {
    const taken = new Map();
    const advanced = new Set();
    for (const fieldset of document.querySelectorAll('[data-pick-kind="feature"]')) {
      const hidden = Boolean(fieldset.closest("[hidden]"));
      const advance = fieldset.dataset.advanceRepeatedRank === "true";
      const mustBeDistinct = advance || fieldset.dataset.unique === "true";
      const allowedTags = featureTagsFrom(fieldset);
      const withinPick = new Set();
      for (const row of fieldset.querySelectorAll("[data-feature-pick-row]")) {
        const select = row.querySelector("[data-feature-choice]");
        const modeLabel = row.querySelector("[data-feature-repeat-mode]");
        const mode = modeLabel?.querySelector("select") ?? null;
        if (hidden) {
          select.value = "";
          if (mode) mode.value = "";
          if (modeLabel) modeLabel.hidden = true;
          if (mode) mode.disabled = true;
          continue;
        }
        for (const option of select.options) {
          const previouslyTaken = taken.get(option.value) ?? 0;
          const repeatable = option.dataset.repeatable === "true";
          const canAdvance = advance && option.dataset.hasNextRank === "true" &&
            !advanced.has(option.value);
          option.disabled = Boolean(option.value) && (
            withinPick.has(option.value) ||
            (previouslyTaken > 0 && mustBeDistinct && !repeatable && !canAdvance) ||
            (allowedTags !== null && !allowedTags.has(option.dataset.featureTag))
          );
        }
        if (select.selectedOptions[0]?.disabled) select.value = "";
        const option = select.selectedOptions[0];
        const value = select.value;
        const previouslyTaken = taken.get(value) ?? 0;
        const mayChooseRepeat = Boolean(value) && advance && previouslyTaken > 0 &&
          option.dataset.repeatable === "true" && option.dataset.hasNextRank === "true";
        if (modeLabel) modeLabel.hidden = !mayChooseRepeat;
        if (mode) {
          mode.disabled = !mayChooseRepeat;
          if (!mayChooseRepeat) {
            mode.value = "";
          } else {
            mode.options[0].disabled = advanced.has(value);
            if (mode.options[0].disabled) mode.value = "repeat";
          }
        }
        if (value) {
          if (advance && previouslyTaken > 0 && option.dataset.hasNextRank === "true" &&
              mode?.value !== "repeat") advanced.add(value);
          taken.set(value, previouslyTaken + 1);
          withinPick.add(value);
        }
      }
    }
    refreshFeatureSourceHints();
    syncPickControls();
  };
  // A restricted choice offers only its options in the allowed groups while its gate is unchosen
  // or takes one of the gate's values. An option it rules out is disabled, and a pick of it is
  // cleared.
  const refreshRestrictions = () => {
    for (const panel of document.querySelectorAll("[data-restrict-field]")) {
      const gate = document.querySelector(`input[type="radio"][name="${panel.dataset.restrictField}"]:checked`);
      const values = JSON.parse(panel.dataset.restrictValues);
      const groups = JSON.parse(panel.dataset.restrictGroups);
      const active = gate === null || values.includes(gate.value);
      for (const radio of panel.querySelectorAll('input[type="radio"]')) {
        radio.disabled = active && !groups.includes(radio.dataset.group);
        if (radio.disabled && radio.checked) {
          radio.checked = false;
          refreshSummary(panel.dataset.choicePanel);
        }
      }
    }
  };
  refreshRestrictions();
  refreshTaggedPicks();
  refreshSkillPickOptions();
  refreshFeaturePickOptions();

  syncFeatureChoicePanels();

  document.addEventListener("input", (event) => {
    const pickSearch = event.target.closest("[data-pick-search]");
    if (pickSearch) {
      filterPickOptions(pickSearch.closest(".pick-dialog"));
      return;
    }
    const choiceSearch = event.target.closest("[data-choice-search]");
    if (choiceSearch) filterChoiceOptions(choiceSearch.closest(".choice-dialog"));
  });

  document.addEventListener("change", (event) => {
    const target = event.target;
    if (target instanceof HTMLSelectElement) {
      if (target.closest('[data-pick-kind="skill"]')) refreshSkillPickOptions();
      if (target.closest('[data-pick-kind="feature"]')) refreshFeaturePickOptions();
      if (target.matches("[data-pick-source]")) syncPickControls();
      if (target.matches("[data-feature-choice]")) syncFeatureChoicePanels();
      const choicePanel = target.closest("[data-feature-choice-for]");
      if (choicePanel) {
        refreshFeatureChoicePatterns(choicePanel);
        refreshFeatureChoiceOptions(choicePanel);
      }
      if (target.closest("[data-replacement-row]")) syncReplacementDetails();
      return;
    }
    const radio = target;
    if (!(radio instanceof HTMLInputElement) || radio.type !== "radio") return;
    refreshSummary(radio.name);
    const adjusted = refreshTemplateChoices(radio);
    const note = document.querySelector("[data-choice-note]");
    if (note) note.hidden = !adjusted;
    refreshRestrictions();
    refreshTaggedPicks();
    if (radio.dataset.templateSelect) revealTables(radio.dataset.templateSelect);
    refreshSkillPickOptions();
    refreshFeaturePickOptions();
    syncPickControls();
    radio.closest("[data-choice-panel]")?.classList.remove("is-missing");
  });

  // The list scrolls, so a chosen option is brought into view when the dialog opens.
  const openDialog = (id) => {
    const dialog = document.getElementById(id);
    if (!dialog || dialog.open) return;
    const search = dialog.querySelector("[data-choice-search]");
    if (search) search.value = "";
    for (const choice of dialog.querySelectorAll(".choice")) choice.classList.remove("search-hidden");
    dialog.showModal();
    const chosen = dialog.querySelector('input[type="radio"]:checked');
    chosen?.closest(".choice")?.scrollIntoView({ block: "nearest" });
    search?.focus();
  };

  const rollChoice = (name) => {
    const options = [...document.querySelectorAll('input[type="radio"]')].filter(
      (radio) =>
        radio.name === name &&
        !radio.closest("[hidden]") &&
        !radio.disabled &&
        !radio.hasAttribute("data-freeform"),
    );
    if (options.length === 0) return;
    const pick = options[Math.floor(Math.random() * options.length)];
    pick.checked = true;
    pick.dispatchEvent(new Event("change", { bubbles: true }));
  };

  // Suggests a name from the chosen templates' names, or from every template's names when no
  // chosen template suggests any. The name typed by the player is replaced.
  const rollName = () => {
    const input = form?.querySelector('input[name="name"]');
    const lists = [...document.querySelectorAll("[data-name-source]")];
    const chosen = new Set(
      [...document.querySelectorAll('input[type="radio"][name^="template-"]:checked')].map((radio) => radio.value),
    );
    const namesOf = (sources) =>
      sources.flatMap((list) => [...list.querySelectorAll("li")].map((item) => item.textContent));
    let names = namesOf(lists.filter((list) => chosen.has(list.dataset.nameSource)));
    if (names.length === 0) names = namesOf(lists);
    if (!input || names.length === 0) return false;
    input.value = names[Math.floor(Math.random() * names.length)];
    return true;
  };

  function templateKindOrder() {
    const kinds = [...new Set(templateRadios.map((radio) => radio.dataset.templateSelect))];
    const dependencies = new Map(kinds.map((kind) => [kind, new Set()]));
    for (const radio of templateRadios) {
      const kind = radio.dataset.templateSelect;
      const dependents = dependencies.get(kind);
      for (const gate of Object.keys(templateData(radio, "compatibleWith", {}))) {
        if (gate !== kind && dependencies.has(gate)) dependents.add(gate);
      }
      for (const requirement of templateData(radio, "templateRequirements", [])) {
        for (const requiredKind of requirement.kinds) {
          if (requiredKind !== kind && dependencies.has(requiredKind)) {
            dependencies.get(requiredKind).add(kind);
          }
        }
      }
    }

    const remaining = new Set(kinds);
    const ordered = [];
    while (remaining.size > 0) {
      const ready = [...remaining].filter((kind) =>
        [...dependencies.get(kind)].every((gate) => !remaining.has(gate)),
      );
      const next = ready.length > 0 ? ready : [remaining.values().next().value];
      for (const kind of next) {
        ordered.push(kind);
        remaining.delete(kind);
      }
    }
    return new Map(ordered.map((kind, index) => [kind, index]));
  }

  // Rolls the visible choices. A template comes before its tables, so rolling it first reveals the
  // tables it needs, and dependent template kinds follow their gates. A restricted choice is rolled
  // after unrestricted ones, so its roll uses its gate's final value.
  const randomizeChoices = (onlyUnchosen) => {
    const rolled = new Set();
    const order = templateKindOrder();
    for (;;) {
      const pending = [...document.querySelectorAll("[data-dice-for]")].filter((dice) => {
        if (rolled.has(dice) || dice.closest("[hidden]")) return false;
        const panel = dice.closest("[data-choice-panel]");
        if (panel?.dataset.optional === "true" && panel.dataset.required !== "true") return false;
        const name = dice.dataset.diceFor;
        const chosen = [...document.querySelectorAll('input[type="radio"]')].some(
          (radio) => radio.name === name && radio.checked,
        );
        return !onlyUnchosen || !chosen;
      });
      pending.sort((left, right) => {
        const rank = (dice) => {
          const name = dice.dataset.diceFor;
          if (!name.startsWith("template-")) return -1;
          return order.get(name.slice("template-".length)) ?? 0;
        };
        return rank(left) - rank(right);
      });
      const next = pending.find((dice) => !dice.closest("[data-restrict-field]")) ?? pending[0];
      if (!next) return;
      rolled.add(next);
      rollChoice(next.dataset.diceFor);
    }
  };

  const shuffle = (items) => {
    for (let i = items.length - 1; i > 0; i--) {
      const j = Math.floor(Math.random() * (i + 1));
      [items[i], items[j]] = [items[j], items[i]];
    }
    return items;
  };

  // Stats are stored in hidden inputs so the cards can show the roll and its modifier. A rolled
  // group may trade one pair of values, or any number when it is marked `data-stat-swap="any"`;
  // an assigned group may be arranged in any order. Reset restores the rolled values, which the
  // server also uses to validate the submission.
  const statCards = [...document.querySelectorAll("[data-stat-card]")];
  const statGroups = new Map();
  for (const card of statCards) {
    if (!card.dataset.statGroup) continue;
    const members = statGroups.get(card.dataset.statGroup) ?? [];
    members.push(card);
    statGroups.set(card.dataset.statGroup, members);
  }
  const statHint = document.querySelector("[data-stat-hint]");
  const statHintDefault = statHint ? statHint.textContent : "";
  const setStatHint = (text) => {
    if (statHint) statHint.textContent = text;
  };
  const statValueOf = (card) =>
    Number(card.querySelector('input[name^="stat-"]')?.value ?? card.dataset.statRolled ?? 0);
  const setStatValue = (card, value) => {
    const input = card.querySelector('input[name^="stat-"]');
    if (input) input.value = String(value);
    const output = card.querySelector("[data-stat-value]");
    if (output) output.textContent = String(value);
    const modifier = card.querySelector("[data-stat-modifier]");
    if (!modifier) return;
    const bands = JSON.parse(card.dataset.statBands || "[]");
    if (bands.length === 0) {
      modifier.hidden = true;
      modifier.textContent = "";
      return;
    }
    let amount = 0;
    for (const [minimum, modifierAmount] of bands) {
      if (value >= Number(minimum)) amount = Number(modifierAmount);
    }
    modifier.hidden = false;
    modifier.textContent = `${amount >= 0 ? "+" : ""}${amount}`;
  };
  const changedStatGroups = new Map();
  let selectedStat = null;
  const clearStatSelection = () => {
    if (!selectedStat) return;
    selectedStat.classList.remove("is-selected");
    selectedStat.querySelector("[data-stat-select]")?.setAttribute("aria-pressed", "false");
    selectedStat = null;
  };
  const selectStat = (card) => {
    clearStatSelection();
    selectedStat = card;
    card.classList.add("is-selected");
    card.querySelector("[data-stat-select]")?.setAttribute("aria-pressed", "true");
  };
  const statGroupIsAssigned = (members) =>
    members.some((card) => card.hasAttribute("data-stat-assigned"));
  const statGroupIsFree = (members) =>
    statGroupIsAssigned(members) || members[0]?.dataset.statSwap === "any";
  const anyFreeStatGroup = () =>
    [...statGroups.values()].some((members) => statGroupIsFree(members));
  const statSelectionHint = (members) =>
    statGroupIsFree(members)
      ? "Now choose the attribute to trade with. This group may be arranged in any order."
      : "Now choose the attribute to trade with.";
  const defaultStatHint = () => statHintDefault;
  const resetStats = () => {
    clearStatSelection();
    changedStatGroups.clear();
    for (const card of statCards) setStatValue(card, Number(card.dataset.statRolled));
    setStatHint(defaultStatHint());
  };
  const swapStats = (card) => {
    const group = card.dataset.statGroup;
    const members = statGroups.get(group) ?? [];
    if (selectedStat === card) {
      clearStatSelection();
      setStatHint(defaultStatHint());
      return;
    }
    if (!selectedStat) {
      selectStat(card);
      setStatHint(statSelectionHint(members));
      return;
    }
    if (selectedStat.dataset.statGroup !== group) {
      selectStat(card);
      setStatHint(statSelectionHint(members));
      return;
    }
    if (!statGroupIsFree(members) && changedStatGroups.get(group)) {
      clearStatSelection();
      setStatHint("This group allows one swap. Reset stats to try another.");
      return;
    }
    const left = statValueOf(selectedStat);
    const right = statValueOf(card);
    setStatValue(selectedStat, right);
    setStatValue(card, left);
    if (!statGroupIsFree(members)) changedStatGroups.set(group, true);
    clearStatSelection();
    setStatHint(
      statGroupIsFree(members)
        ? "Values can be arranged in any order."
        : "One swap used. Reset restores the rolled values.",
    );
  };

  const randomizeStats = () => {
    clearStatSelection();
    for (const [group, members] of statGroups) {
      const rolled = members.map((card) => Number(card.dataset.statRolled));
      let values = [...rolled];
      if (statGroupIsFree(members)) {
        values = shuffle(values);
      } else if (values.length > 1 && Math.random() < 0.5) {
        const first = Math.floor(Math.random() * values.length);
        let second = Math.floor(Math.random() * (values.length - 1));
        if (second >= first) second++;
        [values[first], values[second]] = [values[second], values[first]];
      }
      members.forEach((card, index) => setStatValue(card, values[index]));
      changedStatGroups.set(
        group,
        members.some((card, index) => Number(card.dataset.statRolled) !== values[index]),
      );
    }
    setStatHint(
      anyFreeStatGroup()
        ? "Random arrangement applied. Reset restores the rolled values."
        : "Random swap applied. Reset restores the rolled values.",
    );
  };

  // A rule set's source material may give a standard array. It replaces each of its groups in
  // stat order; the group's swap rule then decides how freely it may be rearranged.
  const standardStats = () => {
    clearStatSelection();
    changedStatGroups.clear();
    for (const members of statGroups.values()) {
      if (!members.every((card) => card.dataset.statStandard !== undefined)) continue;
      for (const card of members) setStatValue(card, Number(card.dataset.statStandard));
    }
    setStatHint(
      anyFreeStatGroup()
        ? "Standard array applied. Arrange the values as you like; Reset restores the roll."
        : "Standard array applied. Randomize rolls new values; Reset restores the roll.",
    );
  };

  // Randomize asks the server for a fresh roll, which the session keeps so the submission is
  // checked against it, then updates the cards in place so the rest of the form is untouched.
  const rerollForm = document.querySelector("[data-reroll-form]");
  const rerollButton = document.querySelector("[data-reroll-stats]");
  const applyRoll = (stats) => {
    clearStatSelection();
    changedStatGroups.clear();
    for (const card of statCards) {
      const value = stats[card.dataset.statId];
      if (!Number.isInteger(value)) continue;
      card.dataset.statRolled = String(value);
      setStatValue(card, value);
    }
  };
  const rerollStats = async () => {
    if (!rerollForm || !rerollButton || rerollButton.disabled) return;
    // The whole form travels, not just the token: a respec's roll is kept under the character
    // the form names, so it must reach the route with the request.
    rerollButton.disabled = true;
    rerollButton.setAttribute("aria-busy", "true");
    setStatHint("Rolling new stats…");
    try {
      const response = await fetch(rerollForm.action, {
        method: "POST",
        headers: {
          Accept: "application/json",
          "Content-Type": "application/x-www-form-urlencoded",
        },
        body: new URLSearchParams(new FormData(rerollForm)),
        credentials: "same-origin",
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok || !payload || typeof payload.stats !== "object") {
        setStatHint(
          payload?.error || "The stats could not be rolled again. Reload the page to try.",
        );
        return;
      }
      applyRoll(payload.stats);
      setStatHint(
        anyFreeStatGroup()
          ? "New stats rolled. Arrange the values as you like; Reset restores this roll."
          : "New stats rolled. Random swap trades a pair; Reset restores this roll.",
      );
    } catch {
      setStatHint("The stats could not be rolled again. Reload the page to try.");
    } finally {
      rerollButton.disabled = false;
      rerollButton.removeAttribute("aria-busy");
    }
  };

  // Do not select the same tagged feature twice.
  const randomizeTaggedPicks = (fieldset, onlyUnchosen) => {
    const selects = [...fieldset.querySelectorAll("select")];
    const taken = new Set(onlyUnchosen ? selects.map((select) => select.value).filter(Boolean) : []);
    for (const select of selects) {
      if (onlyUnchosen && select.value !== "") continue;
      const offered = [...select.options]
        .filter((option) => option.value !== "" && !option.disabled && !taken.has(option.value))
        .map((option) => option.value);
      select.value = offered.length > 0 ? offered[Math.floor(Math.random() * offered.length)] : "";
      if (select.value !== "") taken.add(select.value);
    }
    syncPickControls();
  };

  // Each skill or feature pick takes a value it offers. Feature picks of one pick do not repeat a
  // feature; skill picks may repeat when the pool is smaller than the number of picks. In the
  // unchosen mode a pick the player already set is kept, and its value is not taken again.
  const randomizePicks = (fieldset, onlyUnchosen) => {
    const skillPicks = fieldset.dataset.pickKind === "skill";
    const selects = [...fieldset.querySelectorAll(skillPicks ? "select" : "[data-feature-choice]")];
    if (skillPicks) {
      if (!onlyUnchosen) {
        for (const select of selects) select.value = "";
      }
      refreshSkillPickOptions();
    } else {
      if (!onlyUnchosen) {
        for (const select of selects) select.value = "";
      }
      refreshFeaturePickOptions();
    }
    const taken = new Set(onlyUnchosen ? selects.map((select) => select.value).filter(Boolean) : []);
    for (const select of selects) {
      if (onlyUnchosen && select.value !== "") continue;
      const offered = [...select.options]
        .filter((option) => option.value !== "" && !option.disabled)
        .map((option) => option.value);
      const fresh = offered.filter((value) => !taken.has(value));
      const pool = skillPicks && fresh.length === 0 ? offered : fresh;
      select.value = pool.length > 0 ? pool[Math.floor(Math.random() * pool.length)] : "";
      if (select.value !== "") taken.add(select.value);
      if (skillPicks) refreshSkillPickOptions();
      else refreshFeaturePickOptions();
    }
    syncPickControls();
  };

  // Choices a feature asks for (ability scores, skills, spells) live in panels that the chosen
  // feature reveals. A pattern pick decides how many slots are used, and a pick may offer only
  // the groups an earlier pick chose, so the values are rolled in the order they appear.
  const randomizeFeatureChoices = (onlyUnchosen) => {
    for (const panel of document.querySelectorAll("[data-feature-choice-for]")) {
      if (panel.hidden || panel.closest("[hidden]")) continue;
      for (const patternField of panel.querySelectorAll("[data-pick-field][data-pattern-source]")) {
        if (onlyUnchosen) continue;
        const pattern = featureChoiceFieldSelect(patternField);
        if (!pattern) continue;
        const offered = [...pattern.options].filter((option) => option.value !== "" && !option.disabled);
        if (offered.length > 0) {
          pattern.value = offered[Math.floor(Math.random() * offered.length)].value;
        }
      }
      refreshFeatureChoicePatterns(panel);
      refreshFeatureChoiceOptions(panel);
      const selects = [...panel.querySelectorAll("[data-pick-field][data-pick-group]")]
        .filter((field) => !field.hasAttribute("data-pattern-source") && field.dataset.slot !== "-1")
        .map((field) => featureChoiceFieldSelect(field))
        .filter((select) => select && !select.disabled);
      for (const select of selects) {
        if (onlyUnchosen && select.value !== "") continue;
        refreshFeatureChoiceOptions(panel);
        const offered = [...select.options]
          .filter((option) => option.value !== "" && !option.disabled)
          .map((option) => option.value);
        select.value = offered.length > 0 ? offered[Math.floor(Math.random() * offered.length)] : "";
        refreshFeatureChoiceOptions(panel);
      }
      syncPickControls();
    }
  };

  // --- Ready-made characters -------------------------------------------------------------
  // A rule set's standard characters are JSON objects in the page. Loading one checks its
  // templates, fills its fields, picks, and feature choices, and arranges the stats toward the
  // archetype's priorities. It never submits, so the player can change any part afterwards.

  const presetFor = (id) => {
    const script = [...document.querySelectorAll("[data-character-template-data]")].find(
      (item) => item.dataset.characterTemplateData === id,
    );
    try {
      return JSON.parse(script?.textContent || "null");
    } catch {
      return null;
    }
  };

  const radioNamed = (name, value) =>
    [...document.querySelectorAll('input[type="radio"]')].find(
      (radio) => radio.name === name && radio.value === value,
    );

  const setRadio = (name, value) => {
    const radio = radioNamed(name, value);
    if (!radio) return false;
    radio.checked = true;
    refreshSummary(name);
    return true;
  };

  // A flavor table also accepts the player's own words, so a preset value that is not one of
  // the table's options goes in the write-in box.
  const setFieldValue = (fieldId, value) => {
    const name = `field-${fieldId}`;
    if (setRadio(name, value)) return true;
    const freeform = form?.querySelector(`input[name="${name}-freeform"]`);
    if (freeform) {
      for (const radio of document.querySelectorAll(`input[type="radio"][name="${name}"]`)) {
        radio.checked = false;
      }
      refreshSummary(name);
      freeform.value = value;
      return true;
    }
    const text = form?.querySelector(`[name="${name}"]`);
    if (text && !(text instanceof RadioNodeList)) {
      text.value = value;
      return true;
    }
    return false;
  };

  const pickSelectsBySuffix = (selector, pickId) => {
    const suffix = new RegExp(`-${pickId.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}-(\\d+)$`);
    return [...(form?.querySelectorAll(selector) || [])]
      .filter((select) => suffix.test(select.name || "") && !select.closest("[hidden]"))
      .sort((left, right) => Number(left.name.match(/-(\d+)$/)?.[1] ?? 0) - Number(right.name.match(/-(\d+)$/)?.[1] ?? 0));
  };
  const visibleSelectsForPick = (pickId) => pickSelectsBySuffix("select", pickId);
  // Creation picks have their own fields. A feature choice can share a pick id, such as Magic
  // Initiate's cantrips, so a preset fills only the creation panel's own selects.
  const visibleCreationSelectsForPick = (pickId) =>
    pickSelectsBySuffix('select[name^="creation-pick-"]', pickId);

  const applyPresetStats = (preset) => {
    const priority = Array.isArray(preset.priority) ? preset.priority : [];
    const rank = new Map(priority.map((stat, index) => [stat, index]));
    for (const [group, members] of statGroups) {
      if (members.length === 0) continue;
      const ordered = [...members].sort(
        (left, right) =>
          (rank.get(left.dataset.statId) ?? priority.length) -
          (rank.get(right.dataset.statId) ?? priority.length),
      );
      if (statGroupIsAssigned(members)) {
        const exact = Object.fromEntries(
          members.map((card) => [card.dataset.statId, Number(preset.stats?.[card.dataset.statId])]),
        );
        if (members.every((card) => Number.isInteger(exact[card.dataset.statId]))) {
          for (const card of members) setStatValue(card, exact[card.dataset.statId]);
          changedStatGroups.set(group, true);
          continue;
        }
      }
      if (statGroupIsFree(members)) {
        const values = members.map(statValueOf).sort((left, right) => right - left);
        ordered.forEach((card, index) => setStatValue(card, values[index]));
        changedStatGroups.set(group, true);
        continue;
      }
      if (priority.length === 0 || members.length < 2) continue;
      const base = members.map(statValueOf);
      const score = (values) =>
        ordered.reduce((total, card, index) => {
          const original = members.indexOf(card);
          return total + values[original] * (priority.length - index);
        }, 0);
      let best = [...base];
      let bestScore = score(base);
      for (let left = 0; left < base.length; left++) {
        for (let right = left + 1; right < base.length; right++) {
          const trial = [...base];
          [trial[left], trial[right]] = [trial[right], trial[left]];
          const trialScore = score(trial);
          if (trialScore > bestScore) {
            best = trial;
            bestScore = trialScore;
          }
        }
      }
      best.forEach((value, index) => setStatValue(members[index], value));
      changedStatGroups.set(group, true);
    }
    setStatHint(
      "Ready-made character loaded. You can still trade stats, use the standard array, or roll new ones.",
    );
  };

  const loadCharacterTemplate = (id) => {
    const preset = presetFor(id);
    if (!preset) return;
    for (const radio of templateRadios) radio.checked = false;
    const chosenTemplates = preset.templates || {};
    for (const [kind, templateId] of Object.entries(chosenTemplates)) {
      const radio = templateRadios.find(
        (item) => item.dataset.templateSelect === kind && item.value === templateId,
      );
      if (radio) radio.checked = true;
    }
    refreshTemplateChoices();
    for (const kind of Object.keys(chosenTemplates)) revealTables(kind);
    for (const radio of templateRadios) refreshSummary(radio.name);
    if (preset.pronouns) {
      const radio = [...document.querySelectorAll('input[type="radio"][name="pronouns"]')]
        .find((item) => item.value === preset.pronouns);
      if (radio) {
        radio.checked = true;
        refreshSummary("pronouns");
      }
    }
    for (const [fieldId, value] of Object.entries(preset.fields || {})) {
      setFieldValue(fieldId, value);
    }
    for (const [tableId, value] of Object.entries(preset.tables || {})) {
      setFieldValue(tableId, value);
    }
    for (const [templateId, optionId] of Object.entries(preset.grants || {})) {
      const select = form?.querySelector(`select[name="grant-${templateId}"]`);
      if (select) {
        select.value = optionId;
        select.dispatchEvent(new Event("change", { bubbles: true }));
      }
    }
    refreshRestrictions();
    refreshTaggedPicks();
    for (const [pickId, values] of Object.entries(preset.picks || {})) {
      const selects = visibleSelectsForPick(pickId);
      [...values].forEach((value, index) => {
        if (selects[index]) selects[index].value = value;
      });
    }
    // Starting level picks, such as a wizard's first spells, sit beside the template choices.
    for (const [pickId, values] of Object.entries(preset.creation_picks || {})) {
      const selects = visibleCreationSelectsForPick(pickId);
      [...values].forEach((value, index) => {
        if (selects[index]) selects[index].value = value;
      });
    }
    refreshSkillPickOptions();
    refreshFeaturePickOptions();
    syncFeatureChoicePanels();
    const choiceEntries = Object.entries(preset.feature_choices || {});
    // Apply the choices in the order their controls appear. A spell list must be chosen
    // before spells that belong to it, and a pattern before the slots it decides.
    const choiceControls = [...(form?.querySelectorAll('[name^="feature-choice-"]') || [])];
    const choicePosition = (key) => {
      const [featureId, ...parts] = key.split(":");
      const pickId = parts.join(":").replace(/:pattern$/, "");
      const index = choiceControls.findIndex(
        (control) =>
          control.name === `feature-choice-${featureId}-${pickId}-0` ||
          control.name === `feature-choice-${featureId}-${pickId}-mode`,
      );
      return index < 0 ? Number.MAX_SAFE_INTEGER : index;
    };
    choiceEntries.sort((left, right) => choicePosition(left[0]) - choicePosition(right[0]));
    for (const [key, values] of choiceEntries) {
      const [featureId, ...pickParts] = key.split(":");
      const pickIdWithPattern = pickParts.join(":");
      if (!featureId || !pickIdWithPattern) continue;
      const pattern = pickIdWithPattern.endsWith(":pattern");
      const pickId = pickIdWithPattern.replace(/:pattern$/, "");
      if (pattern) {
        const select = form?.querySelector(
          `select[name="feature-choice-${featureId}-${pickId}-mode"]`,
        );
        if (select && values.length > 0) {
          select.value = values[0];
          select.dispatchEvent(new Event("change", { bubbles: true }));
        }
        continue;
      }
      [...values].forEach((value, index) => {
        const select = form?.querySelector(
          `select[name="feature-choice-${featureId}-${pickId}-${index}"]`,
        );
        if (select) {
          select.value = value;
          select.dispatchEvent(new Event("change", { bubbles: true }));
          return;
        }
        const text = form?.querySelector(
          `input[name="feature-choice-${featureId}-${pickId}-${index}"]`,
        );
        if (text) text.value = value;
      });
    }
    syncFeatureChoicePanels();
    applyPresetStats(preset);
    if (preset.name) {
      const nameInput = form?.querySelector('input[name="name"]');
      if (nameInput && !nameInput.value.trim()) nameInput.value = preset.name;
    }
    const status = document.querySelector("[data-template-status]");
    if (status) {
      status.textContent = `${preset.name || "The ready-made character"} loaded. Change anything you like, then create the character.`;
    }
  };

  // Tagged feature picks follow their fields; the name is rolled after all choices.
  const randomizeAll = (onlyUnchosen) => {
    randomizeChoices(onlyUnchosen);
    if (!onlyUnchosen) randomizeStats();
    for (const fieldset of document.querySelectorAll("[data-tagged-picks]")) {
      if (!fieldset.closest("[hidden]")) randomizeTaggedPicks(fieldset, onlyUnchosen);
    }
    for (const fieldset of document.querySelectorAll("[data-pick-selects]")) {
      if (!fieldset.closest("[hidden]")) randomizePicks(fieldset, onlyUnchosen);
    }
    // A chosen feature pick reveals its choice panel, so the choices come last: otherwise a
    // lineage or feat a random pick just chose would keep its panel hidden and blank.
    syncFeatureChoicePanels();
    randomizeFeatureChoices(onlyUnchosen);
    syncPickControls();
    syncReplacementDetails();
    const input = form?.querySelector('input[name="name"]');
    if (onlyUnchosen && input?.value.trim()) return;
    if (!rollName() && input && !input.value.trim()) input.focus();
  };

  // Enter in a picker's search box must not submit the surrounding form, since the pickers sit
  // inside the campaign and character forms.
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    if (event.target.closest?.("[data-pick-search], [data-choice-search]")) {
      event.preventDefault();
    }
  });

  // The chosen value opens the same dialog as the Choose button, including from the keyboard.
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" && event.key !== " ") return;
    const summary = event.target.closest?.(
      ".pick-summary[data-open-pick], .choice-state[data-open-choice]",
    );
    if (!summary) return;
    event.preventDefault();
    summary.click();
  });

  document.addEventListener("click", (event) => {
    const target = event.target;

    const presetButton = target.closest("[data-character-template]");
    if (presetButton) {
      loadCharacterTemplate(presetButton.dataset.characterTemplate);
      presetButton.closest("dialog")?.close();
      return;
    }

    const dialogOpener = target.closest("[data-open-dialog]");
    if (dialogOpener) {
      document.getElementById(dialogOpener.dataset.openDialog)?.showModal();
      return;
    }

    const dialogCloser = target.closest("[data-close-dialog]");
    if (dialogCloser) {
      dialogCloser.closest("dialog")?.close();
      return;
    }

    const addReplacement = target.closest("[data-add-skill-replacement]");
    if (addReplacement) {
      const rows = addReplacement.closest(".replacement-group")?.querySelector("[data-replacement-rows]");
      const last = rows?.lastElementChild;
      if (last) {
        const row = last.cloneNode(true);
        row.querySelector("span").textContent = `Replacement ${rows.children.length + 1}`;
        row.querySelector("select").value = "";
        rows.append(row);
        syncReplacementDetails();
      }
      return;
    }

    // A click on the dialog element is either its backdrop or its padding. Only a click outside the box closes it.
    if (target instanceof HTMLDialogElement && target.classList.contains("app-dialog")) {
      const rect = target.getBoundingClientRect();
      const outside =
        event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom;
      if (outside) target.close();
      return;
    }

    const pickOpener = target.closest("[data-open-pick]");
    if (pickOpener) {
      const control = pickControlsByName.get(
        pickOpener.dataset.openPick.replace(/^pick-dialog-/, ""),
      );
      if (control) openPickDialog(control);
      return;
    }

    const pickOption = target.closest(".pick-option");
    if (pickOption) {
      // Choosing can rebuild this dialog (the campaign pickers regroup after a rule set change),
      // which replaces the button, so hold the dialog itself first.
      const dialog = pickOption.closest("dialog");
      const control = pickControlsByName.get(
        dialog?.id.replace(/^pick-dialog-/, "") ?? "",
      );
      if (control) {
        choosePickValue(control, pickOption.dataset.value);
        dialog?.close();
      }
      return;
    }

    const clearPick = target.closest("[data-clear-pick]");
    if (clearPick) {
      const dialog = clearPick.closest("dialog");
      const control = pickControlsByName.get(
        dialog?.id.replace(/^pick-dialog-/, "") ?? "",
      );
      if (control) {
        choosePickValue(control, "");
        dialog?.close();
      }
      return;
    }

    const rollPick = target.closest("[data-roll-pick]");
    if (rollPick) {
      const control = rollPick.closest("[data-pick-control]");
      const select = control ? pickSelect(control) : null;
      if (control && select) {
        const offered = [...select.options].filter(
          (option) => option.value !== "" && !option.disabled,
        );
        if (offered.length > 0) {
          choosePickValue(control, offered[Math.floor(Math.random() * offered.length)].value);
        }
      }
      return;
    }

    const statButton = target.closest("[data-stat-select]");
    if (statButton) {
      swapStats(statButton.closest("[data-stat-card]"));
      return;
    }

    if (target.closest("[data-reset-stats]")) {
      resetStats();
      return;
    }

    const opener = target.closest("[data-open-choice]");
    if (opener) {
      openDialog(opener.dataset.openChoice);
      return;
    }

    if (target.closest("[data-close-choice]")) {
      target.closest("dialog")?.close();
      return;
    }

    // Only pointer picks (detail > 0) close the dialog, so arrow-key moves between options do not.
    const dialog = target.closest(".choice")?.closest("dialog");
    if (dialog && event.detail > 0) {
      dialog.close();
      return;
    }

    const dice = target.closest("[data-dice-for]");
    if (dice) {
      rollChoice(dice.dataset.diceFor);
      return;
    }

    if (target.closest("[data-name-dice]")) {
      rollName();
      return;
    }

    if (target.closest("[data-standard-stats]")) {
      standardStats();
      return;
    }

    if (target.closest("[data-reroll-stats]")) {
      event.preventDefault();
      rerollStats();
      return;
    }

    if (target.closest("[data-randomize-stats]")) {
      randomizeStats();
      return;
    }

    const taggedPicks = target.closest("[data-randomize-tagged-picks]")?.closest("[data-tagged-picks]");
    if (taggedPicks) {
      randomizeTaggedPicks(taggedPicks, false);
      return;
    }

    const picks = target.closest("[data-randomize-picks]")?.closest("[data-pick-selects]");
    if (picks) {
      randomizePicks(picks, false);
      return;
    }

    const randomize = target.closest("[data-randomize]");
    if (randomize) {
      randomizeAll(randomize.dataset.randomize === "unchosen");
    }
  });

  // Radios inside a closed dialog are not rendered, so the browser cannot report a missing
  // choice itself. This check covers the same ground and points at the first gap.
  form?.addEventListener("submit", (event) => {
    const error = form.querySelector(".form-error");
    const missing = [...form.querySelectorAll("[data-choice-panel]")].filter((panel) => {
      if (panel.closest("[hidden]")) return false;
      if (panel.querySelector('input[type="radio"]:checked') !== null) return false;
      // A flavor table accepts the player's own words instead of one of its options, and it may
      // stay empty: the server records the detail blank rather than rolling it.
      if (panel.querySelector('input[name$="-freeform"]')) return false;
      return !(panel.dataset.optional === "true" && panel.dataset.required !== "true");
    });
    for (const panel of form.querySelectorAll("[data-choice-panel].is-missing")) {
      if (!missing.includes(panel)) panel.classList.remove("is-missing");
    }
    if (missing.length === 0) {
      if (error) error.hidden = true;
      return;
    }
    event.preventDefault();
    for (const panel of missing) panel.classList.add("is-missing");
    if (error) {
      const missingKinds = new Set(
        missing
          .map((panel) => panel.dataset.choicePanel)
          .filter((name) => name.startsWith("template-"))
          .map((name) => name.slice("template-".length)),
      );
      const requirementMessage = activeRequirements(selectedTemplates()).find((requirement) =>
        requirement.kinds.some((kind) => missingKinds.has(kind)),
      )?.missing_message;
      if (requirementMessage) {
        error.textContent = requirementMessage;
      } else {
        const labels = missing.map((panel) => panel.dataset.choiceLabel).join(", ");
        error.textContent = `Choose an option for: ${labels}.`;
      }
      error.hidden = false;
    }
    const first = missing[0];
    first.querySelector("[data-open-choice]")?.focus();
    first.scrollIntoView({ block: "center" });
  });
})();
