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

function filterLots(form) {
    const sku = form.elements.material_sku.value.trim().toLowerCase();
    const color = form.elements.material_color.value.trim().toLowerCase();
    const matches = master.lots.filter(lot =>
        (!sku || (lot.sku || '').toLowerCase().includes(sku)) &&
        (!color || (lot.color || '').toLowerCase().includes(color)));
    options(form, 'lot', matches);
    form.elements.lot.disabled = matches.length === 0;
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

function customerCard(customer) {
    const node = document.createElement('div');
    node.className = 'customer-card';
    const title = document.createElement('h3');
    title.textContent = customer.name;
    const terms = document.createElement('dl');
    const items = [
        ['請求締め日', '未設定'],
        ['支払までの日数', customer.payment_days == null ? '未設定' : `${customer.payment_days}日`],
        ['税区分', customer.tax_mode || '未設定'],
    ];
    for (const [label, value] of items) {
        const term = document.createElement('dt');
        const description = document.createElement('dd');
        term.textContent = label;
        description.textContent = value;
        terms.append(term, description);
    }
    node.append(title, terms);
    if (customer.contacts?.length) {
        const contactTitle = document.createElement('h4');
        contactTitle.textContent = '連絡先';
        const contactList = document.createElement('ul');
        contactList.className = 'customer-contacts';
        for (const contact of customer.contacts) {
            const item = document.createElement('li');
            const role = contact.role ? `（${contact.role}）` : '';
            item.textContent = `${contact.name}${role}：${contact.email || 'メール未設定'}`;
            contactList.append(item);
        }
        node.append(contactTitle, contactList);
    } else {
        const noContact = document.createElement('p');
        noContact.textContent = '連絡先：未設定';
        node.append(noContact);
    }
    return node;
}

function showCustomerCard(targetId, customer) {
    const target = el(targetId);
    if (!customer) {
        target.hidden = true;
        target.replaceChildren();
        return;
    }
    target.replaceChildren(customerCard(customer));
    target.hidden = false;
}

const states = {draft:'下書き',confirmed:'確定',cancelled:'取消',queued:'着手待ち',in_progress:'作業中',done:'完了'};

async function show(row) {
    const items = await request(endpoint + '/' + row.id);
    current = row;
    el('detail').hidden = false;
    el('title').textContent = row.number + ' ' + row.title;
    table(el('lines'), ['明細','確定数','納品済','残数'], items.map(item =>
        [item.label, item.quantity, item.delivered, (item.quantity - item.delivered) || '未入力']));
    if (sales) {
        const customer = master?.customers.find(item => item.id === row.customer_id);
        showCustomerCard('detail-customer', customer);
    }
    if (sales) {
        el('confirm').disabled = row.status !== 'draft';
    } else {
        const processes = await request('/api/production/jobs/' + row.id + '/processes');
        table(el('processes'), ['順序','工程','設備','状態'], processes.map(process =>
            [process.sequence, process.process_name, process.machine_name || '未割当', process.state]));
        const materials = await request('/api/production/jobs/' + row.id + '/materials');
        table(el('materials'), ['品名','カラー','SKU','入荷ロット','取り置き数','ロット残数'], materials.map(material =>
            [material.material_name, material.color, material.sku, material.lot_code,
             material.reserved_quantity, material.remaining]));
        options(el('deliver'), 'line', items, 'label');
    }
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
        el('customer-cards').replaceChildren(...master.customers.map(customerCard));
        showCustomerCard('selected-customer', master.customers[0]);
        el('create').elements.customer.addEventListener('change', event => {
            const customer = master.customers.find(item => item.id === Number(event.target.value));
            showCustomerCard('selected-customer', customer);
        });
        bind(el('create'), data => request(endpoint, data));
        el('confirm').onclick = run(async () => {
            await request(endpoint + '/' + current.id + '/confirm', {});
            await refresh();
        });
    } else {
        options(el('assign'), 'owner', master.staff);
        options(el('deliver'), 'site', master.sites, 'label');
        options(el('reserve'), 'lot', master.lots);
        el('reserve').elements.material_sku.addEventListener('input', () => filterLots(el('reserve')));
        el('reserve').elements.material_color.addEventListener('input', () => filterLots(el('reserve')));
        bind(el('assign'), data => request(endpoint + '/' + current.id + '/assign', data));
        bind(el('reserve'), data => request(endpoint + '/' + current.id + '/reservations', data));
        bind(el('deliver'), data => request('/api/production/deliveries', {...data, job: current.id, request_key: crypto.randomUUID()}));
    }
    await refresh();
})();