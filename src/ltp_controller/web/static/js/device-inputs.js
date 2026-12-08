// Live input values on device cards (sinks and sources pages).
// Each card holds <div class="device-inputs" id="inputs-DEVICE_ID">; this
// polls /api/inputs and fills those it finds.

function escapeInputText(value) {
    const div = document.createElement('div');
    div.textContent = String(value);
    return div.innerHTML;
}

function loadAllInputs() {
    fetch('/api/inputs')
        .then(r => r.json())
        .then(data => {
            for (const [deviceId, deviceData] of Object.entries(data)) {
                renderInputs(deviceId, deviceData);
            }
        })
        .catch(err => console.error('Failed to load inputs:', err));
}

function renderInputs(deviceId, deviceData) {
    const container = document.getElementById('inputs-' + deviceId);
    if (!container) return;

    const inputs = deviceData.inputs || [];
    if (inputs.length === 0) {
        container.innerHTML = '';
        return;
    }

    // Names, types and values come from the devices: escape them.
    let html = '<h4>Inputs</h4><div class="input-list">';
    for (const input of inputs) {
        const valueClass = input.value === true ? 'input-value-true' :
                          input.value === false ? 'input-value-false' : '';
        const displayValue = typeof input.value === 'boolean' ?
                            (input.value ? 'ON' : 'OFF') : input.value;
        html += `
            <div class="input-row" data-input-id="${escapeInputText(input.input_id)}">
                <span class="input-name">${escapeInputText(input.name)}</span>
                <span class="input-type">${escapeInputText(input.type)}</span>
                <span class="input-value ${valueClass}">${escapeInputText(displayValue)}</span>
            </div>
        `;
    }
    html += '</div>';
    container.innerHTML = html;
}

let inputsRefreshInterval = null;

function startInputsRefresh() {
    loadAllInputs();
    inputsRefreshInterval = setInterval(loadAllInputs, 2000);
}

function stopInputsRefresh() {
    if (inputsRefreshInterval) {
        clearInterval(inputsRefreshInterval);
        inputsRefreshInterval = null;
    }
}

document.addEventListener('DOMContentLoaded', startInputsRefresh);
