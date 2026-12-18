"""Each miner's score for one epoch, and the weights that share the epoch's protocol fees by score. In wei of TAO.

Gas reward:  gas of pool deposits and withdrawals sent by the miner's linked wallets, in full
Fee reward:  protocol fee of the withdrawals to the miner's linked wallets * fee_percent (100-200)
Relaying:    gas of finalized relays * relay_percent * min(1, operator's stake / full_stake_wei)
Score:       gas reward + fee reward + relaying

Total paid:  all protocol fees that RelayerManager collected in the epoch, from every user, but no more
             than the miner emission. Each miner gets that total * its score / all scores. The owner gets
             the rest of the emission. Fees of an epoch in which nobody scores are not carried over.

Everything here works on the public inputs of one epoch (GET /api/v1/rewards/epoch), so anyone can
repeat it. The backend and the validator carry identical copies of this file.

Only money that leaves the miner counts. Relay fees paid by a miner are left out because they go to
another miner, so one person with two hotkeys could collect a reward on them at no cost.
"""
from collections import defaultdict

FIELDS = ("traffic_fees_wei", "traffic_gas_wei", "gas_reward_wei", "fee_reward_wei", "traffic_reward_wei",
          "relay_gas_wei", "relay_reward_wei", "owed_wei")


def score(inputs: dict) -> dict[str, dict[str, int]]:
    """Amounts per hotkey from the epoch's transactions."""
    links = inputs["links"]  # EVM address -> hotkey
    rows = defaultdict(lambda: dict.fromkeys(FIELDS, 0))
    for tx in inputs["traffic"]:
        if hotkey := links.get(tx["wallet"]):
            rows[hotkey]["traffic_gas_wei"] += int(tx["gas_wei"])
    for tx in inputs["fees"]:
        if hotkey := links.get(tx["wallet"]):
            rows[hotkey]["traffic_fees_wei"] += int(tx["fee_wei"])

    # Relay gas is added up per operator, because each operator has its own stake.
    relayed = defaultdict(int)
    stakes = {}
    for tx in inputs["relays"]:
        if links.get(tx["recipient"]) == tx["hotkey"]:
            continue  # A miner relaying to its own wallet earns nothing.
        key = tx["hotkey"], tx["operator"]
        relayed[key] += int(tx["gas_wei"])
        stakes[key] = int(tx["alpha_rao"]) * int(inputs["alpha_price_wei"]) // 10**9
    full = int(inputs["full_stake_wei"])
    for key, gas in relayed.items():
        rows[key[0]]["relay_gas_wei"] += gas
        rows[key[0]]["relay_reward_wei"] += gas * inputs["relay_percent"] * min(full, stakes[key]) // (100 * full)

    for row in rows.values():
        row["gas_reward_wei"] = row["traffic_gas_wei"]
        row["fee_reward_wei"] = row["traffic_fees_wei"] * inputs["fee_percent"] // 100
        row["traffic_reward_wei"] = row["gas_reward_wei"] + row["fee_reward_wei"]
        row["owed_wei"] = row["traffic_reward_wei"] + row["relay_reward_wei"]
    return dict(rows)


def fee_pot(inputs: dict) -> int:
    """All protocol fees collected in the epoch."""
    # Inputs stored before this rule have no list.
    return sum(int(tx["fee_wei"]) for tx in inputs.get("protocol_fees", []))


def payouts(scores: dict[str, int], registered, budget: int, pot: int) -> dict[str, int]:
    """The share of the epoch's fees for each registered miner with a score."""
    payable = {hotkey: amount for hotkey, amount in scores.items() if hotkey in registered and amount > 0}
    total, whole = min(pot, budget), sum(payable.values())
    return {hotkey: total * amount // whole for hotkey, amount in payable.items()}


def allocate(scores: dict[str, int], registered, owner: str, budget: int, pot: int) -> dict[str, float]:
    """Weights, adding up to 1, that pay the miners their shares out of the emission of the budget's period.

    The subnet owner takes what is left, which the chain burns or recycles.
    """
    paid = payouts(scores, registered, budget, pot)
    weights = {hotkey: amount / budget for hotkey, amount in paid.items() if amount}
    rest = budget - sum(paid.values())
    if rest:
        weights[owner] = weights.get(owner, 0) + rest / budget
    return weights
