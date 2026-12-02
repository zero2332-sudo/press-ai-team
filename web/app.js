const sales = location.pathname.startsWith('/sales/');
const endpoint = sales ? '/api/sales/orders' : '/api/production/jobs';
const el = (id) => document.getElementById(id);
let current;
let master;
let overdueOnly = false;
let currentCustomer;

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

const states = {draft:'下書き',confirmed:'確定',cancelled:'取消',queued:'着手待ち',in_progress:'作業中',done:'完了',accepted:'受注済み'};

async function show(row) {
    const items = await request(endpoint + '/' + row.id);
    const outsourcing = sales ? [] : await request(endpoint + '/' + row.id + '/outsourcing');
    current = row;
    el('detail').hidden = false;
    el('title').textContent = row.number + ' ' + row.title;
    table(el('lines'), ['明細','納品先','予定数','納品済','残数'], items.map(item =>
        [item.label, item.site, item.quantity, item.delivered, item.quantity - item.delivered]));
    if (sales) el('confirm').disabled = row.status !== 'draft';
    else {
        options(el('deliver'), 'line', [...new Map(items.map(item => [item.id, item])).values()], 'label');
        renderOutsourcing(outsourcing);
    }
}

// #57 外注の受領日を登録する
function renderOutsourcing(items) {
    el('outsourcing-section').hidden = items.length === 0;
    table(el('outsourcing'), ['外注先','管理番号','戻り予定日','受領日','受領状態','操作'], items.map(item => {
        const received = item.received_on !== null || item.state === 'returned';
        let action = '—';
        if (!received) {
            const form = document.createElement('form');
            const input = document.createElement('input');
            input.name = 'received_on';
            input.type = 'date';
            input.required = true;
            input.setAttribute('aria-label', '受領日');
            const button = document.createElement('button');
            button.textContent = '受領登録';
            form.append(input, button);
            form.onsubmit = run(async () => {
                await request('/api/production/outsourcing/' + item.id + '/receive',
                    Object.fromEntries(new FormData(form)));
                el('message').textContent = '受領を登録しました';
                await show(current);
            });
            action = form;
        }
        return [item.vendor, item.reference, item.promised_on, item.received_on,
            received ? '受領済' : '未受領', action];
    }));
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
    const path = !sales && overdueOnly ? endpoint + '?filter=outsourcing-overdue' : endpoint;
    const rows = await request(path);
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

// #16 取引条件が未登録の顧客だけ絞り込める顧客一覧
async function refreshCustomers() {
    const filter = el('noterms').checked ? '?noterms=1' : '';
    const customers = await request('/api/sales/customers' + filter);
    table(el('customers'), ['顧客コード','顧客名','取引条件','カード'], customers.map(customer => {
        const button = document.createElement('button');
        button.textContent = '開く';
        button.onclick = run(() => showCustomer(customer.id));
        const terms = customer.payment_days == null ? '未登録' : `支払${customer.payment_days}日・${customer.tax_mode}`;
        return [customer.code, customer.name, terms, button];
    }));
}

// #13 #14 顧客カード(取引条件と、役割で絞り込める連絡先)
async function showCustomer(id) {
    const role = currentCustomer === id ? el('role').value : '';
    const card = await request(`/api/sales/customers/${id}` + (role ? '?role=' + encodeURIComponent(role) : ''));
    currentCustomer = id;
    el('customer-card').hidden = false;
    el('customer-name').textContent = `${card.customer.code} ${card.customer.name}`;
    const terms = card.terms[0];
    table(el('terms'), ['支払いまでの日数','税区分'],
        [[terms ? `支払${terms.payment_days}日` : '未登録', terms ? terms.tax_mode : '未登録']]);
    el('terms-form').elements.payment_days.value = terms ? terms.payment_days : '';
    if (terms) el('terms-form').elements.tax_mode.value = terms.tax_mode;
    el('role').replaceChildren(new Option('すべて', ''), ...card.roles.map(name => new Option(name, name)));
    el('role').value = role;
    table(el('contacts'), ['名前','メール','役割'], card.contacts.map(contact =>
        [contact.name, contact.email, contact.role]));
}

// #17 見積一覧(明細数と合計金額)
async function refreshQuotes() {
    const quotes = await request('/api/sales/quotes');
    table(el('quotes'), ['見積番号','件名','取引先','状態','有効期限','明細数','合計金額'], quotes.map(quote =>
        [quote.number, quote.title, quote.customer, states[quote.status] ?? quote.status, quote.expires_on,
         quote.line_count, quote.total.toLocaleString('ja-JP') + '円']));
    options(el('extend'), 'quote', quotes.filter(quote => quote.status === 'draft'), 'number');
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
        el('noterms').onchange = run(refreshCustomers);
        el('role').onchange = run(() => showCustomer(currentCustomer));
        el('terms-form').onsubmit = run(async () => {
            await request(`/api/sales/customers/${currentCustomer}/terms`, Object.fromEntries(new FormData(el('terms-form'))));
            el('message').textContent = '取引条件を保存しました';
            await showCustomer(currentCustomer);
            await refreshCustomers();
        });
        el('extend').onsubmit = run(async () => {
            const data = Object.fromEntries(new FormData(el('extend')));
            const result = await request(`/api/sales/quotes/${data.quote}/extend`, data);
            el('message').textContent = `${result.number} の有効期限を ${result.expires_on} に延長しました`;
            await refreshQuotes();
        });
        await refreshCustomers();
        await refreshQuotes();
    } else {
        options(el('assign'), 'owner', master.staff);
        options(el('deliver'), 'site', master.sites, 'label');
        bind(el('assign'), data => request(endpoint + '/' + current.id + '/assign', data));
        bind(el('deliver'), data => request('/api/production/deliveries', {...data, job: current.id, request_key: crypto.randomUUID()}));
        el('overdue-filter').onclick = run(async () => {
            overdueOnly = !overdueOnly;
            el('overdue-filter').setAttribute('aria-pressed', String(overdueOnly));
            current = undefined;
            el('detail').hidden = true;
            await refresh();
        });
    }
    await refresh();
})();
