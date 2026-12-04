import { updateWalletCard } from './wallet-card.js';

const form = document.querySelector('#card-settings');
const cards = document.querySelectorAll('[data-wallet-card]');
const name = form.elements.business_name;
const goal = form.elements.stamp_goal;
const reward = form.elements.reward;
const previewState = document.querySelector('#card-preview-state');
const min = Number(goal.min);
const max = Number(goal.max);
const steps = form.querySelectorAll('[data-stamp-step]');
const webPreview = document.querySelector('.pro-card-previews [data-wallet-card]:not(.wallet-card-native-preview)');
const qrCaption = webPreview ? addWebQrPreview(webPreview) : null;
let previewGoal = goal.valueAsNumber;
const artworkPreviews = new Map();
const maxImageMb = Number(form.querySelector('[data-image-limit-mb]')?.dataset.imageLimitMb || 1);
const maxImageSize = maxImageMb * 1024 * 1024;

function addWebQrPreview(card) {
  const figure = document.createElement('figure');
  figure.className = 'loyalty-member-qr';
  const image = new Image(148, 148);
  image.src = new URL('./brand/preview-qr.png', import.meta.url).href;
  image.alt = 'Example QR code';
  const caption = document.createElement('figcaption');
  figure.append(image, caption);
  card.after(figure);
  return caption;
}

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
  for (const card of cards) {
    updateWalletCard(card, name.value.trim(), previewGoal, reward.value.trim(),
      previewStamps[state], 'preview', appearance);
  }
  if (qrCaption) {
    qrCaption.textContent = state === 'complete'
      ? 'Show this code to staff to claim your reward.'
      : 'Show this code to staff to collect a stamp.';
  }
  for (const button of steps) {
    const step = Number(button.dataset.stampStep);
    button.disabled = goal.validity.valid && (previewGoal + step < min || previewGoal + step > max);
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
