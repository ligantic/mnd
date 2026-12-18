document.querySelectorAll("[data-signup-other-for]").forEach((container) => {
  const form = container.closest("form");
  const radios = form.querySelectorAll(
    `input[type="radio"][name="${container.dataset.signupOtherFor}"]`
  );
  const detail = container.querySelector("input");
  if (
    !Array.from(radios).some((radio) => radio.closest("[data-signup-other]"))
  ) {
    console.error(
      "The Other option is unavailable for",
      container.dataset.signupOtherFor
    );
    return;
  }

  function update(clear) {
    const selected = Array.from(radios).find((radio) => radio.checked);
    const isOther = selected && selected.closest("[data-signup-other]");
    container.hidden =
      !isOther && !(clear === false && container.querySelector(".invalid-feedback"));
    if (clear && !isOther) {
      detail.value = "";
    }
  }

  radios.forEach((radio) =>
    radio.addEventListener("change", () => update(true))
  );
  update(false);
});
