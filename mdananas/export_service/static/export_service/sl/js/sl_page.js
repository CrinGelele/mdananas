const uploads = document.querySelector('.sl-uploads');
const statusText = document.getElementById('sl-status');
const guide = document.getElementById('sl-guide');
const fileLabel = document.getElementById('sl-file');
const summary = document.getElementById('sl-summary');
const apply = document.getElementById('sl-apply');
const reset = document.getElementById('sl-reset');
let selected;
let selectedFile;
let confirmation;

function clearReport() {
    selected?.classList.remove('selected');
    selected = selectedFile = null;
    confirmation = '';
    guide.hidden = false;
    fileLabel.hidden = summary.hidden = apply.hidden = reset.hidden = true;
    statusText.textContent = '';
    statusText.classList.remove('error');
}

async function upload(form) {
    const data = new FormData(form);
    data.set('file', selectedFile);
    if (confirmation) data.set('confirmation', confirmation);
    const inputs = uploads.querySelectorAll('input[type=file]');
    inputs.forEach(input => { input.disabled = true; });
    form.classList.add('selected', 'loading');
    guide.hidden = apply.hidden = reset.hidden = true;
    fileLabel.hidden = false;
    fileLabel.textContent = form.querySelector('p').textContent + ' · ' + data.get('file').name;
    statusText.textContent = confirmation ? 'Загружаем данные…' : 'Проверяем файл…';

    try {
        const response = await fetch(form.action, {method: 'POST', body: data});
        const result = await response.json();
        if (!response.ok) {
            summary.hidden = true;
            statusText.classList.add('error');
            statusText.textContent = result.message || 'Не удалось обработать файл.';
            return;
        }
        for (const key of ['period', 'added', 'updated', 'unchanged']) {
            document.getElementById(key).textContent = result[key];
        }
        summary.hidden = false;
        const numbers = result.order_numbers_added;
        if (confirmation) {
            statusText.textContent = 'Данные загружены. Теперь можно обновить отчёт в Excel.';
            if (numbers) statusText.textContent += ' Позиций с добавленным номером заказа — ' + numbers + '.';
        } else if (!result.confirmation) {
            statusText.textContent = 'Все позиции уже есть в базе. Изменений нет.';
        } else {
            let message = 'Проверьте период и количество позиций перед загрузкой.';
            if (result.sku_changes) message += ' Замен артикулов — ' + result.sku_changes + '.';
            if (result.decreases) message += ' Уменьшений отгрузки — ' + result.decreases + '.';
            if (numbers) message += ' Позиций, где добавится номер заказа, — ' + numbers + '.';
            statusText.textContent = message;
            confirmation = result.confirmation;
            apply.hidden = false;
            apply.focus();
        }
    } catch {
        statusText.classList.add('error');
        summary.hidden = true;
        statusText.textContent = 'Нет ответа сервера. Выберите файл ещё раз для проверки.';
    } finally {
        form.classList.remove('loading');
        inputs.forEach(input => { input.disabled = false; });
        reset.hidden = false;
        if (apply.hidden) selectedFile = null;
    }
}

uploads.addEventListener('change', event => {
    const input = event.target;
    if (!input.files?.length) return;
    clearReport();
    selected = input.form;
    selectedFile = input.files[0];
    input.value = '';
    upload(selected);
});
apply.addEventListener('click', () => upload(selected));
reset.addEventListener('click', () => {
    const input = selected.querySelector('input[type=file]');
    clearReport();
    input.focus();
});
