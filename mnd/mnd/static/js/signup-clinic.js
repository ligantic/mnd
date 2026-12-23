document.querySelectorAll(".mnd-clinic-options").forEach((group) => {
  const options = group.querySelectorAll('input[name="clinics"]');
  const noClinic = group.querySelector("[data-no-clinic-option] input");

  if (!noClinic) {
    console.error("The no-clinic option is unavailable");
    return;
  }

  options.forEach((option) => {
    option.addEventListener("change", () => {
      if (!option.checked) return;
      if (option === noClinic) {
        options.forEach((clinic) => {
          if (clinic !== noClinic) clinic.checked = false;
        });
      } else {
        noClinic.checked = false;
      }
    });
  });
});

document.querySelectorAll("[data-exclusive-checkboxes]").forEach((group) => {
  const form = group.closest("form");
  const options = group.querySelectorAll('input[name="other_option"]');
  const touched = form.elements.other_option_touched;
  const externalOption = group.querySelector(
    "[data-external-specialist-option] input[name='other_option']"
  );
  const specialistContainer = form.querySelector(
    "[data-external-specialist-field]"
  );
  const specialist = specialistContainer?.querySelector("input");

  if (!externalOption || !specialistContainer || !specialist) {
    console.error(
      "The external neurologist option or specialist field is unavailable"
    );
  }

  function updateSpecialist(clear) {
    if (!specialistContainer || !specialist) return;
    const selected = externalOption?.checked === true;
    specialistContainer.hidden = !selected;
    specialist.required = selected;
    if (clear && !selected) specialist.value = "";
  }

  updateSpecialist(false);

  options.forEach((option) => {
    option.addEventListener("change", () => {
      touched.value = "1";
      if (option.checked) {
        options.forEach((other) => {
          if (other !== option) other.checked = false;
        });
      }
      updateSpecialist(true);
    });
  });
});
