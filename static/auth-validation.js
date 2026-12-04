function fieldError(input) {
  const { validity, value } = input;

  if (validity.valueMissing || (input.name === 'siret' && input.required && !value.trim())) {
    return 'Please fill out this field.';
  }
  if (validity.typeMismatch && input.type === 'email') {
    return 'Please enter a valid email address.';
  }
  if (input.name === 'siret' && !/^[0-9]{14}$/.test(value.replace(/\s/g, ''))) {
    return 'Please enter a 14-digit SIRET number.';
  }
  if (input.minLength > 0 && value.length < input.minLength) {
    return `Please use at least ${input.minLength} characters.`;
  }
  if (input.type === 'password' && new TextEncoder().encode(value).length > 72) {
    return 'This password is too long.';
  }
  if (input.name === 'confirm_password' && value !== input.form.elements.namedItem('password').value) {
    return 'Passwords do not match.';
  }
  return '';
}

for (const form of document.querySelectorAll('form[data-auth-validation]')) {
  const fields = [...form.querySelectorAll('.field input:not([readonly])')].map(input => {
    const feedback = document.createElement('p');
    feedback.id = `${input.id}-error`;
    feedback.className = 'auth-field-error';
    feedback.hidden = true;
    input.after(feedback);
    return { input, feedback, description: input.getAttribute('aria-describedby') };
  });

  function showError(field, message) {
    const { input, feedback, description } = field;
    feedback.textContent = message;
    feedback.hidden = !message;
    const describedBy = message ? [feedback.id, description].filter(Boolean).join(' ') : description;
    if (describedBy) input.setAttribute('aria-describedby', describedBy);
    else input.removeAttribute('aria-describedby');
    if (message) input.setAttribute('aria-invalid', 'true');
    else input.removeAttribute('aria-invalid');
  }

  form.addEventListener('submit', event => {
    const google = event.submitter?.value === 'google';
    let firstInvalid;
    for (const field of fields) {
      const message = google && field.input.name !== 'siret' ? '' : fieldError(field.input);
      showError(field, message);
      if (message && !firstInvalid) firstInvalid = field.input;
    }
    if (firstInvalid) {
      event.preventDefault();
      firstInvalid.focus();
    }
  });

  form.addEventListener('input', event => {
    for (const field of fields) {
      const changed = field.input === event.target ||
        (event.target.name === 'password' && field.input.name === 'confirm_password');
      if (changed && !field.feedback.hidden) showError(field, fieldError(field.input));
    }
  });

  form.noValidate = true;
}
