/* 影子账号页：菜单内嵌 /paper_book.html（独立页面复用同一份数据与逻辑，不抄第二份） */
(function () {
  App.registerPage('/paper-book', {
    render: function (el) {
      el.innerHTML =
        '<iframe src="/paper_book.html" style="width:100%;height:calc(100vh - 90px);' +
        'border:0;background:#f5f7fa;border-radius:6px;"></iframe>';
    },
  });
})();
