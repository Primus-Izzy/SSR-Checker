// Shared page body used by the client-rendered fixtures. It is the same text
// as ssr.html so the client-rendered result can be compared word for word.
window.ACME_BODY = [
  '<nav>',
  '  <a href="/">Home</a>',
  '  <a href="/products/spade">Spade</a>',
  '  <a href="/products/trowel">Trowel</a>',
  '  <a href="/products/hoe">Hoe</a>',
  '</nav>',
  '<main>',
  '  <h1>Spring catalogue</h1>',
  '  <p>Every spade in this catalogue is forged from a single bar of boron steel, heat treated twice and fitted with an ash handle that is shaped by hand.</p>',
  '  <p>Our trowels have a narrow blade for planting bulbs between established perennials, and a rounded tip that slides through clay without bending.</p>',
  '  <p>The draw hoe is the tool our testers reached for most often. It cuts weeds just below the surface and leaves the soil structure undisturbed.</p>',
  '  <h2>Care instructions</h2>',
  '  <p>Wipe the blades after use, oil them before winter storage and keep the handles out of direct sunlight to stop the wood from drying out.</p>',
  '</main>',
  '<footer>Acme Garden Tools, a fictional company used for testing.</footer>'
].join('\n');

window.acmeSetHead = function (title, description) {
  document.title = title;
  var meta = document.querySelector('meta[name="description"]');
  if (!meta) {
    meta = document.createElement('meta');
    meta.setAttribute('name', 'description');
    document.head.appendChild(meta);
  }
  meta.setAttribute('content', description);
};
