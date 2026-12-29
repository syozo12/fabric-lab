// Forensic Evidence Management Application JS

document.addEventListener('DOMContentLoaded', () => {
  // 1. Prevent duplicate form submissions
  document.querySelectorAll('form').forEach(form => {
    form.addEventListener('submit', (e) => {
      const submitBtn = form.querySelector('button[type="submit"]');
      if (submitBtn) {
        // Only disable if form is valid
        if (form.checkValidity()) {
          submitBtn.disabled = true;
          const origText = submitBtn.innerHTML;
          submitBtn.setAttribute('data-orig-text', origText);
          submitBtn.innerHTML = `
            <span style="display:inline-block; width:14px; height:14px; border:2px solid #fff; border-top-color:transparent; border-radius:50%; animation:spin 0.8s linear infinite; vertical-align:middle; margin-right:6px;"></span>
            Processing...
          `;
        }
      }
    });
  });

  // 2. Hash Expansion & Click-to-Copy
  document.querySelectorAll('.hash-font').forEach(el => {
    el.title = 'Click to copy full 64-char SHA-256';
    el.addEventListener('click', () => {
      const fullHash = el.getAttribute('data-full-hash');
      if (fullHash) {
        navigator.clipboard.writeText(fullHash).then(() => {
          const original = el.innerText;
          el.innerText = 'COPIED!';
          el.style.borderColor = '#10b981';
          el.style.color = '#34d399';
          setTimeout(() => {
            el.innerText = original;
            el.style.borderColor = '';
            el.style.color = '';
          }, 1500);
        }).catch(() => {
          prompt('Full 64-char SHA-256 Hash:', fullHash);
        });
      }
    });
  });
});

// Segment player selector
function playSegment(startTime, segmentLabel, videoUrl) {
  const player = document.getElementById('evidenceVideoPlayer');
  if (!player) return;

  if (videoUrl) {
    player.src = videoUrl;
    player.load();
    player.play();
  } else if (startTime !== undefined) {
    player.currentTime = parseFloat(startTime);
    player.play();
  }

  const labelEl = document.getElementById('currentPlayingLabel');
  if (labelEl && segmentLabel) {
    labelEl.innerText = `Currently Playing: ${segmentLabel} (${startTime}s)`;
  }
}
