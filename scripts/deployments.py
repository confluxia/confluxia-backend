"""Refresh the testnet deployment and ABI subset from the sibling Hardhat repo."""
import json
from pathlib import Path

root = Path('../contracts/ignition/deployments/chain-945')
active = set(json.loads((root / "deployed_addresses.json").read_text()).values())
rows = {}
abi = {}
for line in (root / 'journal.jsonl').read_text().splitlines():
    if not line.strip():
        continue
    entry = json.loads(line)
    receipt = entry.get('receipt', {})
    if receipt.get('status') != 'SUCCESS' or not receipt.get('contractAddress'):
        continue
    if receipt["contractAddress"] not in active:
        continue
    name = entry['futureId']
    print(name, receipt['blockNumber'])
    artifact = root / 'artifacts' / (name + '.json')
    if not artifact.exists():
        continue
    address = receipt['contractAddress']
    rows[address] = dict(address=address, start_block=receipt['blockNumber'], trading_pool='TAOConfluxia' in name)
    for item in json.loads(artifact.read_text())['abi']:
        if item['type'] in ('event', 'function'):
            signature = item['name'] + '(' + ','.join(a['type'] for a in item['inputs']) + ')'
            abi[signature] = [item['type'], [[a['name'], a.get('indexed', False)] for a in item['inputs']]]
assert active == rows.keys()
Path('deployments/testnet.json').write_text(json.dumps(list(rows.values()), indent=2) + '\n')
Path('confluxia/signatures.json').write_text(json.dumps(abi, sort_keys=True, indent=2) + '\n')
