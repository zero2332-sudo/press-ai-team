const sales = location.pathname.startsWith('/sales/');
const endpoint = sales ? '/api/sales/orders' : '/api/production/jobs';
const el = (id) => document.getElementById(id);
let current;
let master;

async function request(path, data) {
    const options = data === undefined ? {} : {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)
    };
    const result = await fetch(path, options);
    const json = await result.json();
    if (!result.ok) throw new Error(json.error);
    return json;
}

function options(form, key, items, label = 'name') {
    form.elements[key].replaceChildren(...items.map(item => new Option(item[label], item.id)));
}

function table(target, headers, rows) {
    const node = document.createElement('table');
    const header = node.createTHead().insertRow();
    for (const name of headers) {
        const cell = document.createElement('th');
        cell.textContent = name;
        header.append(cell);
    }
    const body = node.createTBody();
    for (const values of rows) {
        const row = body.insertRow();
        for (const value of values) {
            const cell = row.insertCell();
            if (value instanceof Node) cell.append(value);
            else cell.textContent = value ?? '—';
        }
    }
    target.replaceChildren(node);
}

const states = {draft:'下書き',confirmed:'確定',cancelled:'取消',queued:'着手待ち',in_progress:'作業中',done:'完了'};

async function show(row) {
    const items = await request(endpoint + '/' + row.id);
    const inspections = sales ? [] : await request(endpoint + '/' + row.id + '/failed-inspections');
    current = row;
    el('detail').hidden = false;
    el('title').textContent = row.number + ' ' + row.title;
    table(el('lines'), ['明細','確定数','納品済','残数'], items.map(item =>
        [item.label, item.quantity, item.delivered, (item.quantity - item.delivered) || '未入力']));
    if (sales) el('confirm').disabled = row.status !== 'draft';
    else {
        options(el('deliver'), 'line', items, 'label');
        renderFailedInspections(inspections);
    }
}

function textBlock(value) {
    const block = document.createElement('div');
    block.className = 'pre-wrap';
    block.textContent = value || '—';
    return block;
}

function renderFailedInspections(inspections) {
    el('quality-section').hidden = inspections.length === 0;
    const rows = inspections.flatMap(inspection => {
        const findings = inspection.findings.length ? inspection.findings : [null];
        return findings.map(finding => [
            inspection.process, inspection.started_on, inspection.ended_on,
            inspection.good_count, inspection.inspected, inspection.rejected,
            finding ? textBlock(finding.finding) : '指摘なし',
            finding ? textBlock(finding.resolution) : '—',
        ]);
    });
    table(el('quality'), ['工程','実績開始','実績終了','良品数','検査数','不合格数','指摘','対応内容'], rows);
}

function run(action) {
    return async event => {
        event?.preventDefault();
        el('message').textContent = '';
        try { await action(event); }
        catch (error) { el('message').textContent = error.message; }
    };
}

async function refresh() {
    const rows = await request(endpoint);
    table(el('list'), ['番号','件名',sales ? '取引先' : '担当','状態','納期','詳細'], rows.map(row => {
        const button = document.createElement('button');
        button.textContent = '開く';
        button.onclick = run(() => show(row));
        return [row.number, row.title, sales ? row.customer : row.owner, states[row.status], row.due_on, button];
    }));
    if (current) {
        const updated = rows.find(row => row.id === current.id);
        if (updated) await show(updated);
    }
}

function bind(form, action) {
    form.onsubmit = run(async () => {
        const data = Object.fromEntries(new FormData(form));
        await action(data);
        el('message').textContent = '登録しました';
        await refresh();
    });
}

run(async () => {
    master = await request('/api/master');
    el('refresh').onclick = run(refresh);
    if (sales) {
        options(el('create'), 'customer', master.customers);
        options(el('create'), 'product', master.products);
        bind(el('create'), data => request(endpoint, data));
        el('confirm').onclick = run(async () => {
            await request(endpoint + '/' + current.id + '/confirm', {});
            await refresh();
        });
    } else {
        options(el('assign'), 'owner', master.staff);
        options(el('deliver'), 'site', master.sites, 'label');
        bind(el('assign'), data => request(endpoint + '/' + current.id + '/assign', data));
        bind(el('deliver'), data => request('/api/production/deliveries', {...data, job: current.id, request_key: crypto.randomUUID()}));
    }
    await refresh();
})();