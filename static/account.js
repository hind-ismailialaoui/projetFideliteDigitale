const recoveryEmail = document.getElementById('recovery-email');
const emailVerified = document.getElementById('email-verified');
const emailVerifiedText = document.getElementById('email-verified-text');
const verifyEmailButton = document.getElementById('verify-email-button');

recoveryEmail.addEventListener('input', () => {
  const email = recoveryEmail.value.trim();
  // A check describes only the saved address; unsaved edits are never verified.
  if (emailVerified) {
    const changed = email !== emailVerified.dataset.email;
    emailVerified.hidden = changed;
    emailVerifiedText.hidden = changed;
  }
  if (verifyEmailButton) verifyEmailButton.hidden = email !== verifyEmailButton.dataset.email;
});
