(() => {
  const integerFormat = new Intl.NumberFormat('pt-BR');

  function cents(rawValue) {
    const value = rawValue.trim();
    if (!/^-?(?:[0-9]+(?:[.,][0-9]{1,2})?|[0-9]{1,3}(?:\.[0-9]{3})+,[0-9]{1,2})$/.test(value)) return null;
    const normalized = value.includes(',') ? value.replaceAll('.', '').replace(',', '.') : value;
    const [reais, fraction = ''] = normalized.replace(/^-/, '').split('.');
    return BigInt(reais + fraction.padEnd(2, '0')) * (normalized.startsWith('-') ? -1n : 1n);
  }

  function update(form) {
    const netInput = form?.elements.namedItem('valor_pago_liquido');
    const grossInput = form?.elements.namedItem('valor_pago');
    if (!netInput || !grossInput || netInput.disabled) return;

    const gross = cents(grossInput.value);
    const net = cents(netInput.value);
    let error = '';
    if (netInput.value.trim() && net === null) {
      error = 'Informe o valor pago líquido com até duas casas decimais, como 1.234,56.';
    } else if (net !== null && net < 0n) {
      error = 'Informe um valor pago líquido não negativo.';
    } else if (net !== null && gross !== null && net > gross) {
      error = 'O valor pago líquido não pode ser superior ao valor pago bruto.';
    }
    netInput.setCustomValidity(error);

    const difference = form.querySelector('[data-nf-difference]');
    if (difference) {
      difference.hidden = Boolean(error) || gross === null || net === null;
      if (!difference.hidden) {
        const amount = gross - net;
        difference.querySelector('output').value = `R$ ${integerFormat.format(amount / 100n)},${String(amount % 100n).padStart(2, '0')}`;
      }
    }
  }

  for (const eventName of ['input', 'change']) {
    document.addEventListener(eventName, event => {
      if (event.target.matches('[name="valor_pago"], [name="valor_pago_liquido"]')) update(event.target.form);
    });
  }

  function validate(event, form) {
    if (!form?.elements.namedItem('valor_pago_liquido')) return;
    update(form);
    if (form.reportValidity()) return;
    event.preventDefault();
    event.stopImmediatePropagation();
  }

  document.addEventListener('submit', event => validate(event, event.target), true);
  document.addEventListener('click', event => {
    const button = event.target.closest('#btnSalvarNF');
    if (button) validate(event, button.closest('.modal')?.querySelector('#formEditarNF') || document.getElementById('formEditarNF'));
  }, true);
})();
