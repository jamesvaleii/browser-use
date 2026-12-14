"""Local evidence for a caller-owned policy on one text-field write."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from conftest import script
from pydantic_ai.messages import ToolReturnPart

from browser_use import Tools
from browser_use.agent.loop import Session, build_agent, run
from browser_use.repl import Repl

PAGE = b"""<!doctype html><meta charset="utf-8"><input id="draft">
<script>
const field = document.querySelector('#draft');
const mode = new URL(location.href).searchParams.get('mode');
if (mode === 'deny') field.value = 'Operator draft';
window.inputs = 0;
window.changes = 0;
field.addEventListener('input', () => {
  window.inputs++;
  if (mode === 'clear') field.value = '';
});
field.addEventListener('change', () => window.changes++);
</script>"""
STATE = "JSON.stringify({value:document.querySelector('#draft').value,inputs:window.inputs,changes:window.changes})"


@pytest.fixture
def fixture_url():
	class Handler(BaseHTTPRequestHandler):
		def do_GET(self):
			self.send_response(200)
			self.send_header('Content-Type', 'text/html; charset=utf-8')
			self.send_header('Content-Length', str(len(PAGE)))
			self.end_headers()
			self.wfile.write(PAGE)

		def log_message(self, *_args):
			pass

	with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
		thread = threading.Thread(target=server.serve_forever, daemon=True)
		thread.start()
		try:
			yield f'http://127.0.0.1:{server.server_port}/form'
		finally:
			server.shutdown()
			thread.join()


@pytest.mark.parametrize('mode,expected', [('deny', 'denied'), ('retain', 'observed_match'), ('clear', 'observed_mismatch')])
async def test_caller_gate_and_field_effect(daemon, tmp_path, fixture_url, mode, expected):
	url = f'{fixture_url}?mode={mode}'
	repl = Repl(tmp_path, daemon)
	tools = Tools()
	write_calls = []

	async def cell(code):
		reply = await repl.call('exec', code, 20)
		assert reply['error'] is None, reply
		return reply['output'].strip()

	async def observe():
		return json.loads(await cell(f'print(js({STATE!r}))'))

	@tools.action('Attempt an approved write to the selected fixture field')
	async def candidate_write(value: str) -> dict:
		target = await cell("print(js(\"location.href + ':' + document.querySelectorAll('#draft').length\"))")
		if mode == 'deny' or target != f'{url}:1' or value != 'Riverside':
			return {'status': 'denied', 'dispatched': False}
		write_calls.append(value)
		await cell(f'fill_input("#draft", {value!r}, clear_first=False)')
		after = await observe()
		status = 'observed_match' if after['value'] == value else 'observed_mismatch'
		return {'status': status, 'dispatched': True}

	try:
		await cell(f'new_tab({url!r}); wait_for_load()')
		before = await observe()
		model, _ = script(
			('candidate_write', {'value': 'Riverside'}),
			('finish', {'success': True, 'result': 'Fixture finished'}),
		)
		result = await run(
			build_agent(model, tools=tools.functions), 'Attempt the fixture write.', Session(repl), 'function:test'
		)
		assert result.status == 'completed', result.error
		receipts = [
			part.content
			for message in result.messages
			for part in message.parts
			if isinstance(part, ToolReturnPart) and part.tool_name == 'candidate_write'
		]
		assert receipts == [{'status': expected, 'dispatched': mode != 'deny'}]
		after = await observe()
		assert before['inputs'] == before['changes'] == 0
		if mode == 'deny':
			assert after == before and not write_calls
		else:
			assert write_calls == ['Riverside']
			assert after['value'] == ('Riverside' if mode == 'retain' else '')
			assert after['inputs'] > 0 and after['changes'] == 1
		print(json.dumps({'scenario': mode, 'result': expected, 'helper_calls': len(write_calls), **after}))
	finally:
		await repl.close()
