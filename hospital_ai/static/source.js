function drawReaderAnnotations() {
  for (const preview of document.querySelectorAll('.page-preview[data-regions]')) {
    const canvas = preview.querySelector('canvas');
    if (!canvas || canvas.dataset.ready) continue;
    canvas.dataset.ready = 'true';
    const image = preview.querySelector('img');
    const regions = JSON.parse(preview.dataset.regions);
    const draw = () => {
      if (!image.naturalWidth) return;
      canvas.width = image.naturalWidth;
      canvas.height = image.naturalHeight;
      const context = canvas.getContext('2d');
      context.lineWidth = Math.max(2, canvas.width / 550);
      for (const region of regions) {
        const [x0, y0, x1, y1] = region.bounds;
        if (region.kind === 'quote' || region.kind === 'quote-coarse') {
          context.fillStyle = 'rgba(255, 196, 0, 0.34)';
          context.fillRect(x0, y0, x1 - x0, y1 - y0);
        } else {
          context.strokeStyle = region.kind === 'context' ? '#9a6b00' : 'rgba(177, 37, 32, 0.75)';
          context.strokeRect(x0, y0, x1 - x0, y1 - y0);
        }
      }
    };
    if (image.complete) draw();
    else image.addEventListener('load', draw, { once: true });
  }
}

document.addEventListener('DOMContentLoaded', drawReaderAnnotations);
document.addEventListener('htmx:afterSwap', drawReaderAnnotations);
