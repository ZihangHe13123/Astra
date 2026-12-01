// Chrome serializes this function alone for a single top-frame fill/type.
export function monacoAdapterWrite(token, text) {
  let mutated = false;
  try {
    if (typeof token !== 'string' || token.length !== 32 || !/^[0-9a-f]{32}$/.test(token) ||
        typeof text !== 'string' || text.length > 12000 || text.includes('\r')) {
      return {phase:'pre', reason:'invalid_arguments'};
    }
    const root = document.querySelector('[data-astra-editor-target="' + token + '"]');
    if (!root) return {phase:'pre', reason:'target_not_found'};
    root.removeAttribute('data-astra-editor-target');

    const api = window.monaco?.editor;
    const readOnly = api?.EditorOption?.readOnly;
    if (typeof api?.getEditors !== 'function' || readOnly == null) return {phase:'pre', reason:'api_unavailable'};
    const editors = api.getEditors().filter(editor => editor.getDomNode() === root);
    if (!editors.length) return {phase:'pre', reason:'editor_not_found'};
    if (editors.length !== 1) return {phase:'pre', reason:'ambiguous'};
    const [editor] = editors;
    const model = editor.getModel();
    if (!model) return {phase:'pre', reason:'no_model'};
    if (editor.getOption(readOnly)) return {phase:'pre', reason:'readonly'};

    editor.pushUndoStop();
    mutated = true;
    const applied = editor.executeEdits('astra-browser-control', [
      {range:model.getFullModelRange(), text, forceMoveMarkers:true},
    ]) === true;
    editor.pushUndoStop();
    const {endLineNumber:line, endColumn:column} = model.getFullModelRange();
    if (!Number.isSafeInteger(line) || !Number.isSafeInteger(column) || line < 1 || column < 1)
      throw new Error('Invalid model end position');
    editor.setSelection({startLineNumber:line, startColumn:column, endLineNumber:line, endColumn:column});
    editor.revealPosition({lineNumber:line, column});
    const value = model.getValue(1);
    if (typeof value !== 'string') throw new Error('Invalid model readback');
    return {phase:'post', applied, matches:value === text, sameModel:editor.getModel() === model,
      value:value.slice(0,12000), valueTruncated:value.length > 12000, cursor:{line,column}};
  } catch (error) {
    return {phase:mutated ? 'post' : 'pre', reason:'exception', message:String(error?.message ?? error).slice(0,200)};
  }
}
