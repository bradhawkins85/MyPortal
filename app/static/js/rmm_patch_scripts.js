// Pre and post scripts in the patch policy editor (rmm/_patch_scripts.html):
// show a chosen script's own fields, and hide the options when none is chosen.
(function () {
  'use strict';

  const form = document.querySelector('[data-rmm-patch-form]');
  if (!form) return;

  form.querySelectorAll('[data-patch-script]').forEach((group) => {
    const phase = group.getAttribute('data-patch-script');
    const select = group.querySelector('[data-patch-script-select]');
    const values = group.querySelector('[data-patch-script-values]');
    const options = group.querySelectorAll('[data-patch-script-option]');
    const loadedScript = select.value;
    const loadedFields = Array.from(values.childNodes);

    function update() {
      options.forEach((option) => { option.hidden = select.value === ''; });
      values.hidden = !values.querySelector('input');
    }
    function showFields() {
      if (select.value === loadedScript) {
        // Keep what was saved or typed for the script the page opened with.
        values.replaceChildren(...loadedFields);
      } else {
        const template = Array.from(form.querySelectorAll('template[data-patch-script-fields]'))
          .find((item) => item.getAttribute('data-patch-script-fields') === select.value);
        const fields = template ? template.content.cloneNode(true) : document.createDocumentFragment();
        fields.querySelectorAll('*').forEach((element) => {
          ['id', 'for', 'name', 'aria-describedby'].forEach((name) => {
            const value = element.getAttribute(name);
            if (value) element.setAttribute(name, value.replace('__PHASE__', phase));
          });
        });
        values.replaceChildren(fields);
      }
      update();
    }

    select.addEventListener('change', showFields);
    form.addEventListener('ae:discarded', showFields);
    update();
  });
})();
