// Hydration: the server already sent the content. The client reads the
// hydration data and adds one client-only widget.
(function () {
  var data = JSON.parse(document.getElementById('__NEXT_DATA__').textContent);
  var box = document.getElementById('recommended');
  box.className = 'recommended';
  box.innerHTML = '<h2>Recommended for you</h2>' +
    '<p>Based on your recent visits we think you will like the ' +
    data.props.pageProps.products[0].name.toLowerCase() + ' and matching gloves.</p>';
})();
