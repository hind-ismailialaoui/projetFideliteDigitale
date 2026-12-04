const periodPicker = document.querySelector('.pro-insights-period');

if (periodPicker) {
  document.addEventListener('click', event => {
    if (!periodPicker.contains(event.target)) periodPicker.open = false;
  });
  periodPicker.addEventListener('keydown', event => {
    if (event.key === 'Escape' && periodPicker.open) {
      periodPicker.open = false;
      periodPicker.querySelector('summary').focus();
    }
  });
}

const bars = document.querySelectorAll('.pro-chart-bar');
const selection = document.querySelector('[data-chart-selection]');

if (bars.length && selection) {
  let selected = bars[0];
  const showBar = bar => {
    selected.setAttribute('aria-pressed', 'false');
    selected = bar;
    selected.setAttribute('aria-pressed', 'true');
    selection.textContent = bar.dataset.chartLabel;
  };

  for (const bar of bars) bar.addEventListener('click', () => showBar(bar));
  showBar(bars[bars.length - 1]);
}
