export async function postQr(dialog, qr, fields = {}) {
  const csrf = dialog.querySelector('[data-qr-csrf]').value;
  const response = await fetch(dialog.dataset.scanUrl, {
    method: 'POST',
    body: new URLSearchParams({ csrf_token: csrf, qr, ...fields }),
  });
  const result = response.headers.get('content-type')?.includes('application/json')
    ? await response.json() : null;
  if (!response.ok || !result) {
    throw new Error(result?.error || 'The scan could not be saved. Please try again.');
  }
  return result;
}

export function createQrScanner(dialog, submit, showResult) {
  const scanner = dialog.querySelector('[data-qr-scanner]');
  const video = scanner.querySelector('video');
  const status = scanner.querySelector('[data-qr-status]');
  const retry = scanner.querySelector('[data-qr-retry]');
  const photo = scanner.querySelector('[data-qr-photo]');
  const photoButton = scanner.querySelector('[data-qr-photo-button]');
  const canvas = document.createElement('canvas');
  const context = canvas.getContext('2d', { willReadFrequently: true });

  let stream;
  let timer;
  let operation = 0;

  function stopCamera() {
    window.clearTimeout(timer);
    stream?.getTracks().forEach(track => track.stop());
    stream = null;
    video.srcObject = null;
  }

  function stop() {
    stopCamera();
    retry.hidden = true;
    photoButton.disabled = false;
    return ++operation;
  }

  function active(current) {
    return dialog.open && current === operation;
  }

  function decode(source, width, height) {
    const scale = Math.min(1, 960 / Math.max(width, height));
    canvas.width = Math.max(1, Math.round(width * scale));
    canvas.height = Math.max(1, Math.round(height * scale));
    context.drawImage(source, 0, 0, canvas.width, canvas.height);
    const pixels = context.getImageData(0, 0, canvas.width, canvas.height);
    return window.jsQR(pixels.data, pixels.width, pixels.height)?.data;
  }

  function scanError(message) {
    stopCamera();
    status.textContent = message;
    retry.hidden = !navigator.mediaDevices?.getUserMedia;
  }

  function decoderReady() {
    if (typeof window.jsQR === 'function' && context) return true;
    scanError('The QR reader could not load. Refresh the page and try again.');
    return false;
  }

  async function submitCode(qr, current) {
    stopCamera();
    photoButton.disabled = true;
    status.textContent = dialog.dataset.scanWorking;
    try {
      const result = await submit(qr);
      if (active(current)) showResult(result);
    } catch (error) {
      if (active(current)) scanError(error.message);
    } finally {
      if (active(current)) photoButton.disabled = false;
    }
  }

  async function start() {
    const current = stop();
    scanner.hidden = false;
    if (!decoderReady()) return;
    if (!navigator.mediaDevices?.getUserMedia) {
      status.textContent = 'Open SOGRA over HTTPS to use the camera, or choose a QR image.';
      return;
    }

    status.textContent = 'Opening the camera…';
    try {
      const camera = await navigator.mediaDevices.getUserMedia({
        audio: false,
        video: { facingMode: { ideal: 'environment' }, width: { ideal: 960 } },
      });
      if (!active(current)) {
        camera.getTracks().forEach(track => track.stop());
        return;
      }
      stream = camera;
      video.srcObject = camera;
      await video.play();
      if (!active(current)) return;
      status.textContent = 'Place the QR code inside the frame.';
      const readFrame = () => {
        if (!active(current)) return;
        if (video.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA && video.videoWidth) {
          const qr = decode(video, video.videoWidth, video.videoHeight);
          if (qr) {
            submitCode(qr, current);
            return;
          }
        }
        timer = window.setTimeout(readFrame, 160);
      };
      readFrame();
    } catch {
      if (active(current)) scanError('Camera unavailable. Check permissions or choose a QR image.');
    }
  }

  retry.addEventListener('click', start);
  photoButton.addEventListener('click', () => photo.click());
  photo.addEventListener('change', async () => {
    const file = photo.files[0];
    photo.value = '';
    if (!file || !dialog.open || !decoderReady()) return;
    const current = stop();
    status.textContent = 'Reading the QR image…';
    const url = URL.createObjectURL(file);
    try {
      const image = new Image();
      image.src = url;
      await image.decode();
      if (!active(current)) return;
      const qr = decode(image, image.naturalWidth, image.naturalHeight);
      if (qr) {
        await submitCode(qr, current);
      } else {
        scanError('No QR code was found. Try another image or scan with the camera.');
      }
    } catch {
      if (active(current)) scanError('We couldn’t read this image. Try a PNG or JPG.');
    } finally {
      URL.revokeObjectURL(url);
    }
  });

  dialog.addEventListener('close', () => {
    if (!dialog.open) stop();
  });
  window.addEventListener('pagehide', stop);
  return { start, stop, scanner };
}
