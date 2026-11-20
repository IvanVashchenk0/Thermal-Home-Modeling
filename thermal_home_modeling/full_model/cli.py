"""Historical full-model verification. Production uses residential-batch."""
import argparse
import json
from pathlib import Path
from .campaign import verify, exports, campaign_lock

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('verify','recover'))
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    with campaign_lock(args.output):
        if args.action == 'recover':
            exports(args.output)
        result = verify(args.output)
    print(json.dumps(result,indent=2))
    return 0 if result['complete'] else 1
