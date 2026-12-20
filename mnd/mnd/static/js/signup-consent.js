document.addEventListener("DOMContentLoaded", () => {
  const allOption = document.querySelector(
    'input[name="mode"][value="all"]'
  );
  const individualOption = document.querySelector(
    'input[name="mode"][value="individual"]'
  );
  const answers = Array.from(
    document.querySelectorAll('input[type="checkbox"][name^="consent_"]')
  );

  function updateAnswers() {
    const allSelected = allOption.checked;
    answers.forEach(answer => {
      if (allSelected) answer.checked = true;
      answer.disabled = !individualOption.checked;
    });
  }

  allOption.addEventListener("change", updateAnswers);
  individualOption.addEventListener("change", updateAnswers);
  updateAnswers();
});
