(() => {
  const pad = (value) => String(value).padStart(2, '0');
  document.querySelectorAll('[data-m365-history-completed]').forEach((element) => {
    const completedAt = new Date(element.dateTime);
    if (Number.isNaN(completedAt.getTime())) return;
    element.textContent = `${completedAt.getFullYear()}-${pad(completedAt.getMonth() + 1)}-${pad(completedAt.getDate())} ${pad(completedAt.getHours())}:${pad(completedAt.getMinutes())}`;
  });
})();
