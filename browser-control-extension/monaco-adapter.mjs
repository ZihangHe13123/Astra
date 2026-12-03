// Chrome serializes this function alone for a single top-frame fill/type.
export function monacoAdapterWrite(token, text, modelId, versionId) {
  let mutated = false;
  try {
    if (typeof token !== 'string' || token.length !== 32 || !/^[0-9a-f]{32}$/.test(token) ||
        typeof text !== 'string' || text.length > 12000 || text.includes('\r') ||
        !((modelId === null && versionId === null) ||
          (typeof modelId === 'string' && modelId.length > 0 && modelId.length <= 200 &&
           Number.isSafeInteger(versionId) && versionId > 0))) {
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

    if (modelId === null) return {phase:'pre', reason:'no_observation'};
    if (String(model.id).slice(0,200) !== modelId || model.getVersionId() !== versionId)
      return {phase:'pre', reason:'stale_model'};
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

// Chrome serializes this read-only function alone, without the module's scope.
export function monacoAdapterObserve(tokens) {
  try {
    if (!Array.isArray(tokens) || tokens.length < 1 || tokens.length > 20 ||
        new Set(tokens).size !== tokens.length ||
        ![...tokens].every(token => typeof token === 'string' && token.length === 32 && /^[0-9a-f]{32}$/.test(token))) {
      return {reason:'invalid_arguments'};
    }
    const observations = tokens.map(token => {
      const root = document.querySelector('[data-astra-editor-observe="' + token + '"]');
      if (!root) return {token, reason:'target_not_found'};
      root.removeAttribute('data-astra-editor-observe');
      const api = window.monaco?.editor;
      if (typeof api?.getEditors !== 'function') return {token, reason:'api_unavailable'};
      const editors = api.getEditors().filter(editor => editor.getDomNode() === root);
      if (!editors.length) return {token, reason:'editor_not_found'};
      if (editors.length !== 1) return {token, reason:'ambiguous'};
      const model = editors[0].getModel();
      if (!model) return {token, reason:'no_model'};
      const modelId = String(model.id).slice(0,200), versionId = model.getVersionId();
      return Number.isSafeInteger(versionId) && versionId > 0
        ? {token, modelId, versionId} : {token, reason:'invalid_model'};
    });
    return {observations};
  } catch (error) {
    return {reason:'exception', message:String(error?.message ?? error).slice(0,200)};
  }
}
