"use strict";

document.addEventListener("DOMContentLoaded", () => {
  const policyControls = document.querySelectorAll(
    '.m365-best-practices-settings input[name="enabled"][data-policy-group]'
  );

  policyControls.forEach((control) => {
    control.addEventListener("change", () => {
      if (!control.checked) return;

      policyControls.forEach((candidate) => {
        if (
          candidate !== control &&
          candidate.dataset.policyGroup === control.dataset.policyGroup
        ) {
          candidate.checked = false;
        }
      });
    });
  });

  // Narrow a long list of checks; hidden checks keep their settings.
  document.querySelectorAll("[data-bp-set-filter]").forEach((filter) => {
    const body = filter.closest(".ce-section__body");
    const items = Array.from(body.querySelectorAll("[data-bp-set-item]"));
    const empty = body.querySelector("[data-bp-set-empty]");
    filter.addEventListener("input", () => {
      const query = filter.value.trim().toLowerCase();
      let shown = 0;
      items.forEach((item) => {
        const matches = !query || item.querySelector(".bp-set__about").textContent.toLowerCase().includes(query);
        item.hidden = !matches;
        if (matches) shown += 1;
      });
      empty.hidden = shown > 0;
    });
    filter.addEventListener("keydown", (event) => {
      if (event.key === "Enter") event.preventDefault();
    });
  });
});
