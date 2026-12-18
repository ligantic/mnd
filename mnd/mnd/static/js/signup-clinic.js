document.querySelectorAll("[data-exclusive-checkboxes]").forEach((group) => {
  const options = group.querySelectorAll('input[name="other_option"]');
  const touched = group.closest("form").elements.other_option_touched;

  options.forEach((option) => {
    option.addEventListener("change", () => {
      touched.value = "1";
      if (option.checked) {
        options.forEach((other) => {
          if (other !== option) other.checked = false;
        });
      }
    });
  });
});
