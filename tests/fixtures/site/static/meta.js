// The body is server rendered, but JavaScript replaces the title and the
// SEO meta tags after load, so crawlers that do not run JavaScript see
// different metadata from what users see.
(function () {
  document.title = 'Title set by JavaScript';
  document.querySelector('meta[name="description"]').setAttribute('content', 'Description set by JavaScript');
  document.querySelector('meta[property="og:title"]').setAttribute('content', 'OG title set by JavaScript');
  var link = document.createElement('link');
  link.rel = 'canonical';
  link.href = '/js-meta';
  document.head.appendChild(link);
})();
