import { createQrScanner, postQr } from './qr-scanner.js';
import { updateWalletCard } from './wallet-card.js';

const dialog = document.querySelector('#loyalty-dialog');
const title = document.querySelector('#loyalty-dialog-title');
const dialogContent = dialog.querySelector('.loyalty-dialog-content');
const confirmation = document.querySelector('#loyalty-confirmation');
const walletCard = confirmation.querySelector('[data-wallet-card]');
const cardNotice = confirmation.querySelector('[data-card-notice]');
const cardDates = confirmation.querySelector('[data-card-dates]');
const memberQr = confirmation.querySelector('.loyalty-member-qr');
const memberImage = memberQr.querySelector('img');
const qrCaption = memberQr.querySelector('figcaption');
const rewardSummary = confirmation.querySelector('.loyalty-reward-summary');
const rewardName = confirmation.querySelector('[data-reward-name]');
const rewardMessage = confirmation.querySelector('[data-reward-message]');
const newCycle = confirmation.querySelector('.loyalty-new-cycle');
const wallet = document.querySelector('#loyalty-wallet-link');
const googleWallet = document.querySelector('#loyalty-google-wallet');
const walletActions = document.querySelector('#loyalty-wallet-actions');
const list = document.querySelector('#loyalty-list');
const order = document.querySelector('#loyalty-order');
const archive = document.querySelector('#loyalty-archive');
const archiveList = document.querySelector('#loyalty-archive-list');
const empty = document.querySelector('#loyalty-empty');
const rowTemplate = document.querySelector('#loyalty-card-row-template');
const cards = new Map(Array.from(document.querySelectorAll('[data-card-id]'), row => [row.dataset.cardId, row]));
const compareNames = new Intl.Collator('fr', { sensitivity: 'base', numeric: true }).compare;
const offerDate = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' });
const isAndroid = navigator.userAgentData?.platform === 'Android' || /\bAndroid\b/i.test(navigator.userAgent);
const isIPhone = !isAndroid && /\biPhone\b/i.test(navigator.userAgent);
let selectedCard;
let refreshTimer;
let nextCard;

const camera = createQrScanner(dialog, qr => postQr(dialog, qr), card => {
  if (card.shop_url) {
    window.location.assign(card.shop_url);
    return;
  }
  displayCard(card);
  showCard(card, card.added ? 'Card added' : 'Card already added');
});

function stopRefreshing() {
  selectedCard = null;
  window.clearTimeout(refreshTimer);
}

function displayDetails(card) {
  const archived = Boolean(card.archived_at);
  const expired = card.archive_reason === 'expired';
  const rewardReady = Boolean(card.reward_qr_url);
  confirmation.toggleAttribute('data-archived', archived);
  cardNotice.hidden = archived || !(card.enrollment_closed || card.relaunched);
  cardNotice.textContent = card.enrollment_closed
    ? (rewardReady ? 'Sign-ups are closed. You can still claim your reward.'
      : 'Sign-ups are closed. You can finish this card and claim your reward.')
    : 'This card belongs to a relaunched offer.';
  const dates = [];
  if (!archived && !rewardReady && card.stamp_ends_on) {
    dates.push(`Collect stamps through ${offerDate.format(new Date(card.stamp_ends_on))}.`);
  }
  if (!archived && card.reward_ends_on) {
    dates.push(`Claim your reward through ${offerDate.format(new Date(card.reward_ends_on))}.`);
  }
  cardDates.textContent = dates.join(' ');
  cardDates.hidden = !dates.length;
  rewardSummary.hidden = !archived && !rewardReady;
  rewardName.hidden = expired;
  if (archived || rewardReady) {
    const heading = expired ? 'Offer ended' : archived ? 'Reward collected' : 'Congratulations!';
    if (title.textContent !== heading) title.textContent = heading;
    rewardName.textContent = card.reward || 'Loyalty reward';
    rewardMessage.textContent = expired ? 'Your stamp history is saved.'
      : archived ? 'This card has been archived.' : 'You’ve earned your reward.';
  }
  nextCard = card.next_card || null;
  newCycle.hidden = !nextCard;
  updateWalletCard(walletCard, card.name, card.stamp_goal, (rewardSummary.hidden || expired) ? card.reward : '',
    card.stamps, card.id, card.appearance);
  const qrUrl = card.reward_qr_url || card.qr_url;
  if (qrUrl) {
    memberImage.alt = rewardReady ? 'Your reward QR code' : 'Your customer QR code';
    qrCaption.textContent = rewardReady
      ? 'Show this code to staff to claim your reward.'
      : 'Show this code to staff to collect a stamp.';
    if (memberImage.getAttribute('src') !== qrUrl) memberImage.src = qrUrl;
  } else {
    memberImage.removeAttribute('src');
  }
  memberQr.hidden = !qrUrl;
  const appleWalletUrl = !isAndroid && card.wallet_url;
  const googleWalletUrl = !isIPhone && card.google_wallet_url;
  if (appleWalletUrl) {
    wallet.href = appleWalletUrl;
  } else {
    wallet.removeAttribute('href');
  }
  wallet.hidden = !appleWalletUrl;
  if (googleWalletUrl) {
    googleWallet.action = googleWalletUrl;
  } else {
    googleWallet.removeAttribute('action');
  }
  googleWallet.hidden = !googleWalletUrl;
  walletActions.hidden = wallet.hidden && googleWallet.hidden;
}

async function refreshCard(selection) {
  if (!dialog.open || selectedCard !== selection) return;
  try {
    if (!document.hidden) {
      const response = await fetch(selection.details_url);
      if (response.status === 401 || response.status === 404) {
        if (selectedCard === selection) stopRefreshing();
        return;
      }
      if (response.ok && selectedCard === selection) {
        const card = await response.json();
        if (selectedCard === selection && dialog.open) {
          displayCard(card);
          if (card.next_card) displayCard(card.next_card);
          displayDetails(card);
          if (card.archived_at) stopRefreshing();
        }
      }
    }
  } catch {
    // Keep the open card scannable while the connection recovers.
  } finally {
    if (dialog.open && selectedCard === selection) {
      refreshTimer = window.setTimeout(() => refreshCard(selection), 4000);
    }
  }
}

function showCard(card, heading) {
  camera.stop();
  camera.scanner.hidden = true;
  confirmation.hidden = false;
  title.textContent = heading;
  displayDetails(card);
  if (!dialog.open) dialog.showModal();
  title.focus({ preventScroll: true });
  dialogContent.scrollTop = 0;
  stopRefreshing();
  if (card.details_url) {
    selectedCard = card;
    refreshCard(card);
  }
}

function sortActiveCards() {
  const items = [...list.children];
  items.sort((first, second) => compareNames(first.querySelector('.loyalty-card-name').textContent,
    second.querySelector('.loyalty-card-name').textContent));
  items.forEach((item, index) => {
    if (item !== list.children[index]) list.insertBefore(item, list.children[index]);
  });
}

function updateThumbnail(row, name, appearance) {
  const thumbnail = row.querySelector('.loyalty-card-thumbnail');
  const initial = thumbnail.querySelector('.loyalty-card-initial');
  const image = thumbnail.querySelector('img');
  const source = appearance.logo || appearance.banner;
  thumbnail.style.setProperty('--card-background', appearance.background || '');
  thumbnail.style.setProperty('--card-foreground', appearance.foreground || '');
  initial.textContent = [...name][0]?.toLocaleUpperCase('fr') || '';
  if (source && image.getAttribute('src') !== source) image.src = source;
  if (!source) image.removeAttribute('src');
  const showImage = Boolean(source) && (!image.complete || image.naturalWidth > 0);
  initial.hidden = showImage;
  image.hidden = !showImage;
  image.classList.toggle('loyalty-card-thumbnail-banner', !appearance.logo && Boolean(appearance.banner));
}

function displayCard(card) {
  let row = cards.get(card.id);
  const destination = card.archived_at ? archiveList : list;
  if (!row) {
    row = rowTemplate.content.firstElementChild.cloneNode(true);
    row.dataset.cardId = card.id;
    cards.set(card.id, row);
  }
  const moved = row.parentElement !== destination;
  if (moved) destination.prepend(row);
  const name = row.querySelector('.loyalty-card-name');
  const renamed = name.textContent !== card.name;
  name.textContent = card.name;
  const progress = `${card.stamps} of ${card.stamp_goal} stamps`;
  row.querySelector('.loyalty-card-count').textContent = card.archive_reason === 'expired' ? `Offer ended · ${progress}`
    : card.archived_at ? 'Collected' : card.reward_qr_url ? 'Reward ready' : progress;
  const state = row.querySelector('.loyalty-card-state');
  state.hidden = Boolean(card.archived_at) || !(card.enrollment_closed || card.relaunched);
  state.textContent = card.enrollment_closed ? 'Sign-ups closed' : card.relaunched ? 'Relaunched offer' : '';
  row.dataset.walletUrl = card.wallet_url || '';
  row.dataset.googleWalletUrl = card.google_wallet_url || '';
  row.dataset.detailsUrl = card.details_url || '';
  row.dataset.qrUrl = card.qr_url || '';
  row.dataset.rewardQrUrl = card.reward_qr_url || '';
  row.dataset.archivedAt = card.archived_at || '';
  row.dataset.archiveReason = card.archive_reason || '';
  row.dataset.stampEndsOn = card.stamp_ends_on || '';
  row.dataset.rewardEndsOn = card.reward_ends_on || '';
  row.dataset.enrollmentClosed = String(Boolean(card.enrollment_closed));
  row.dataset.relaunched = String(Boolean(card.relaunched));
  row.dataset.stampGoal = card.stamp_goal;
  row.dataset.stamps = card.stamps;
  row.dataset.reward = card.reward;
  const appearance = card.appearance || {};
  row.dataset.cardAppearance = JSON.stringify(appearance);
  updateThumbnail(row, card.name, appearance);
  if (destination === list && (moved || renamed)) sortActiveCards();
  order.hidden = list.children.length < 2;
  list.hidden = !list.children.length;
  empty.hidden = !list.hidden;
  archive.hidden = !archiveList.children.length;
}

document.querySelector('#loyalty-add').addEventListener('click', () => {
  stopRefreshing();
  confirmation.hidden = true;
  title.textContent = 'Scan a QR code';
  dialog.showModal();
  title.focus({ preventScroll: true });
  dialogContent.scrollTop = 0;
  camera.start();
});
function readCardRow(row) {
  return {
    id: row.dataset.cardId,
    name: row.querySelector('.loyalty-card-name').textContent,
    stamp_goal: Number(row.dataset.stampGoal),
    stamps: Number(row.dataset.stamps),
    reward: row.dataset.reward,
    wallet_url: row.dataset.walletUrl,
    google_wallet_url: row.dataset.googleWalletUrl,
    details_url: row.dataset.detailsUrl,
    qr_url: row.dataset.qrUrl,
    reward_qr_url: row.dataset.rewardQrUrl,
    archived_at: row.dataset.archivedAt,
    archive_reason: row.dataset.archiveReason,
    stamp_ends_on: row.dataset.stampEndsOn,
    reward_ends_on: row.dataset.rewardEndsOn,
    enrollment_closed: row.dataset.enrollmentClosed === 'true',
    relaunched: row.dataset.relaunched === 'true',
    appearance: JSON.parse(row.dataset.cardAppearance || '{}'),
  };
}
function showCardRow(row) {
  if (row) showCard(readCardRow(row), 'Loyalty card');
}
function openCardRow(event) {
  showCardRow(event.target.closest('[data-card-id]'));
}
const collection = list.closest('.loyalty-cards');
collection.addEventListener('click', openCardRow);
collection.addEventListener('error', ({ target: image }) => {
  if (!image.matches('.loyalty-card-thumbnail-image')) return;
  image.hidden = true;
  image.previousElementSibling.hidden = false;
}, true);
newCycle.addEventListener('click', () => {
  if (nextCard) showCard(nextCard, 'New loyalty card');
});
dialog.addEventListener('close', () => {
  if (!dialog.open) stopRefreshing();
});
window.addEventListener('pagehide', stopRefreshing);
sortActiveCards();
showCardRow(cards.get(document.body.dataset.initialCard));
