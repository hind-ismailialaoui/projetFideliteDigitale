import { updateWalletCard } from './wallet-card.js';

const form = document.querySelector('#card-settings');
const cards = document.querySelectorAll('[data-wallet-card]');
const googleWallet = document.querySelector('[data-google-wallet-preview]');
const name = form.elements.business_name;
const goal = form.elements.stamp_goal;
const reward = form.elements.reward;
const previewState = document.querySelector('#card-preview-state');
const min = Number(goal.min);
const max = Number(goal.max);
const steps = form.querySelectorAll('[data-stamp-step]');
const qrCaption = document.querySelector('[data-web-preview-caption]');
let previewGoal = goal.valueAsNumber;
const artworkPreviews = new Map();
const maxImageMb = Number(form.querySelector('[data-image-limit-mb]')?.dataset.imageLimitMb || 1);
const maxImageSize = maxImageMb * 1024 * 1024;

function previewArtwork(kind) {
  const field = form.elements.namedItem(kind);
  if (!field) return '';
  const file = field.files[0];
  const previous = artworkPreviews.get(kind);
  if (previous && previous.file === file) return previous.url;
  if (previous) URL.revokeObjectURL(previous.url);
  artworkPreviews.delete(kind);

  field.setCustomValidity(file?.size > maxImageSize ? `Choose an image up to ${maxImageMb} MB.` : '');
  if (file && !field.validationMessage) {
    const url = URL.createObjectURL(file);
    artworkPreviews.set(kind, { file, url });
    return url;
  }
  return form.elements.namedItem(`remove_${kind}`)?.checked ? '' : field.dataset.savedArtwork;
}

function contrastingText(hex) {
  const channels = [1, 3, 5].map(index => parseInt(hex.slice(index, index + 2), 16) / 255);
  const linear = channels.map(value => value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4);
  return linear[0] * 0.2126 + linear[1] * 0.7152 + linear[2] * 0.0722 < 0.179 ? '#ffffff' : '#000000';
}

function refreshGoogleWallet(title, progress, rewardText, rewardReady, appearance) {
  googleWallet.style.setProperty('--card-background', appearance.background);
  googleWallet.style.setProperty('--card-foreground', appearance.foreground);
  googleWallet.querySelector('[data-google-wallet-title]').textContent = title || 'Your business';
  googleWallet.querySelector('[data-google-wallet-progress]').textContent = progress;
  googleWallet.querySelector('[data-google-wallet-reward]').hidden = !rewardText && !rewardReady;
  googleWallet.querySelector('[data-google-wallet-reward-value]').textContent = rewardText || 'Loyalty reward';
  googleWallet.querySelector('[data-google-wallet-reward-label]').textContent = rewardReady ? 'Reward ready' : 'Reward';
  googleWallet.querySelector('[data-google-wallet-action]').textContent = rewardReady ? 'Claim your reward' : 'Collect a stamp';
  const logo = googleWallet.querySelector('[data-google-wallet-logo]');
  const source = appearance.logo || logo.dataset.logoFallback;
  if (logo.getAttribute('src') !== source) logo.src = source;
  const banner = googleWallet.querySelector('[data-google-wallet-banner]');
  if (appearance.banner && banner.getAttribute('src') !== appearance.banner) banner.src = appearance.banner;
  if (!appearance.banner) banner.removeAttribute('src');
  banner.hidden = !appearance.banner;
}

function refresh() {
  if (goal.validity.valid) previewGoal = goal.valueAsNumber;
  const state = previewState?.value ?? 'progress';
  const previewStamps = {
    empty: 0,
    progress: Math.ceil(previewGoal / 2),
    complete: previewGoal,
  };
  const background = form.elements.namedItem('background')?.value || '#191919';
  const stampColor = form.elements.namedItem('stamp_color')?.value || '#191919';
  const appearance = {
    background,
    foreground: contrastingText(background),
    stamp_color: stampColor,
    stamp_background: contrastingText(stampColor),
    logo: previewArtwork('logo'),
    banner: previewArtwork('banner'),
  };
  const title = name.value.trim();
  const rewardText = reward.value.trim();
  const stamps = previewStamps[state];
  for (const card of cards) updateWalletCard(card, title, previewGoal, rewardText, stamps, 'preview', appearance);
  refreshGoogleWallet(title, `${stamps} / ${previewGoal}`, rewardText, state === 'complete', appearance);
  if (qrCaption) {
    qrCaption.textContent = state === 'complete'
      ? 'Show this code to staff to claim your reward.'
      : 'Show this code to staff to collect a stamp.';
  }
  for (const button of steps) {
    const step = Number(button.dataset.stampStep);
    button.disabled = goal.readOnly || (goal.validity.valid && (previewGoal + step < min || previewGoal + step > max));
  }
}

for (const button of steps) {
  button.addEventListener('click', () => {
    const value = Number.isFinite(goal.valueAsNumber) ? goal.valueAsNumber : previewGoal;
    goal.value = Math.min(max, Math.max(min, Math.round(value) + Number(button.dataset.stampStep)));
    refresh();
  });
}

form.addEventListener('input', refresh);
previewState?.addEventListener('change', refresh);
if (!form.querySelector('button[type="submit"]')) form.addEventListener('submit', event => event.preventDefault());
refresh();
