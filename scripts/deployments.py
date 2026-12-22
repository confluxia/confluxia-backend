"""Refresh the contract list and ABI subset from the sibling Hardhat repo. Pass 964 for mainnet.

Without a deployment only the ABI is refreshed. Run `yarn hardhat build` in the contracts repo first. After an
upgrade of the relayer manager this adds its new functions and events and leaves the contract list unchanged.
"""
import json
import sys
from pathlib import Path

# The index follows the proxy. Listing the implementation would change the list, and force a reindex, on upgrades.
IMPLEMENTATION = 'ManagerImplementation'
COMPILED = [
    'contracts/confluxia/ConfluxiaRelayerManager.sol/ConfluxiaRelayerManager.json',
    'contracts/confluxia/TAOConfluxia.sol/TAOConfluxia.json',
    '@openzeppelin/contracts/governance/TimelockController.sol/TimelockController.json',
    '@openzeppelin/contracts/proxy/transparent/TransparentUpgradeableProxy.sol/TransparentUpgradeableProxy.json',
]


def deployed_contracts(root):
    """Contracts of one Ignition deployment, in order of deployment."""
    blocks = {}
    for line in (root / 'journal.jsonl').read_text().splitlines():
        receipt = json.loads(line).get('receipt', {}) if line.strip() else {}
        if receipt.get('status') == 'SUCCESS' and receipt.get('contractAddress'):
            blocks[receipt['contractAddress'].lower()] = receipt['blockNumber']
    rows = {}
    for future, address in json.loads((root / 'deployed_addresses.json').read_text()).items():
        name = future.split('#')[-1]
        if name == IMPLEMENTATION:
            continue
        # The proxy is recorded twice: as the proxy, and as the manager that clients call.
        manager = name == 'ConfluxiaRelayerManager'
        if address.lower() in rows and not manager:
            continue
        rows[address.lower()] = dict(
            address=address, start_block=blocks[address.lower()], name=name,
            trading_pool=name.startswith('TAOConfluxia'), relayer_manager=manager)
    if sum(row['relayer_manager'] for row in rows.values()) != 1:
        raise SystemExit('The deployment has no relayer manager')
    return sorted(rows.values(), key=lambda row: row['start_block'])


def signatures(artifacts):
    abi = {}
    for artifact in artifacts:
        for item in json.loads(artifact.read_text())['abi']:
            if item['type'] in ('event', 'function'):
                signature = item['name'] + '(' + ','.join(a['type'] for a in item['inputs']) + ')'
                abi[signature] = [item['type'], [[a['name'], a.get('indexed', False)] for a in item['inputs']]]
    return abi


def main():
    chain = sys.argv[1] if len(sys.argv) > 1 else '945'
    output = {'945': 'testnet', '964': 'mainnet'}[chain]
    contracts = Path('../../contracts')
    root = contracts / 'ignition/deployments' / ('chain-' + chain)
    target = Path('confluxia/signatures.json')
    # Keep known signatures: the contracts in use can be older than the build.
    abi = json.loads(target.read_text())
    if (root / 'deployed_addresses.json').exists():
        rows = deployed_contracts(root)
        Path('deployments', output + '.json').write_text(json.dumps(rows, indent=2) + '\n')
        for row in rows:
            print(row['name'], row['address'], row['start_block'])
        abi |= signatures(sorted((root / 'artifacts').glob('*.json')))
    else:
        print(f'No deployment for chain {chain}. Refreshed only the ABI')
    abi |= signatures([contracts / 'artifacts' / path for path in COMPILED])
    target.write_text(json.dumps(abi, sort_keys=True, indent=2) + '\n')


if __name__ == '__main__':
    main()
