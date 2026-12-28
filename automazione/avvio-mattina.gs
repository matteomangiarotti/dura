// Avvia ogni mattina, tra le 8:25 e le 8:55 ora italiana, il download dei dati
// Garmin di Dura su GitHub. Gira nel tuo account Google (script.google.com):
// non servono ne' il PC ne' Claude.
//
// Il token NON va scritto qui: va in Impostazioni progetto > Proprieta' script,
// con nome GITHUB_TOKEN. Poi si esegue una volta sola la funzione "installa".

const AZIONE = 'https://api.github.com/repos/matteomangiarotti/dura/actions/workflows/sync_garmin.yml/dispatches';

function installa() {
  ScriptApp.getProjectTriggers()
    .filter(t => t.getHandlerFunction() === 'scaricaGarmin')
    .forEach(t => ScriptApp.deleteTrigger(t));
  scaricaGarmin(); // prova subito: se il token non va, si ferma qui con un errore
  ScriptApp.newTrigger('scaricaGarmin').timeBased()
    .everyDays(1).atHour(8).nearMinute(40).inTimezone('Europe/Rome').create();
  console.log('Fatto: download avviato adesso, e poi ogni mattina prima delle 9.');
}

function scaricaGarmin() {
  const token = PropertiesService.getScriptProperties().getProperty('GITHUB_TOKEN');
  if (!token) throw new Error('Manca GITHUB_TOKEN nelle Proprieta\' script');
  const r = UrlFetchApp.fetch(AZIONE, {
    method: 'post',
    contentType: 'application/json',
    headers: { Authorization: 'Bearer ' + token.trim(), Accept: 'application/vnd.github+json' },
    payload: JSON.stringify({ ref: 'main' }),
    muteHttpExceptions: true,
  });
  // Con un errore Google manda una mail: cosi' si sa se il token e' scaduto.
  if (r.getResponseCode() >= 300) throw new Error('GitHub ha risposto ' + r.getResponseCode());
}
