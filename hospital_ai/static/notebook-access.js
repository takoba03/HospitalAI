for (const form of document.querySelectorAll('[data-scope-form]')) {
  form.addEventListener('submit', event => {
    const scope = form.elements.namedItem('visibility').value;
    const department = form.elements.namedItem('department').value;
    const before = form.dataset.beforeScope;
    const wider = (scope === 'all' && before !== 'all') ||
      (scope === 'dept' && (before === 'private' || (before === 'dept' && department !== form.dataset.beforeDepartment)));
    if (wider) {
      if (!window.confirm('公開範囲を広げると、選んだ範囲の職員が登録済みの資料を閲覧できます。保存しますか？')) {
        event.preventDefault();
        return;
      }
      form.elements.namedItem('confirm_share').checked = true;
    }
  });
}
