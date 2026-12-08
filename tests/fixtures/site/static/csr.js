// Client-side rendered single page app: nothing useful is in the HTML the
// server sends; everything below is created in the browser.
(function () {
  var s = document.createElement('script');
  s.src = '/static/content.js';
  s.onload = function () {
    document.getElementById('root').innerHTML = window.ACME_BODY;
    window.acmeSetHead('Acme Garden Tools - Spring catalogue',
                       'Hand-forged garden tools, tested in real allotments.');
    var ld = document.createElement('script');
    ld.type = 'application/ld+json';
    ld.text = JSON.stringify({"@context": "https://schema.org", "@type": "Organization",
                              "name": "Acme Garden Tools", "url": "https://acme.test/"});
    document.head.appendChild(ld);
  };
  document.head.appendChild(s);
})();
