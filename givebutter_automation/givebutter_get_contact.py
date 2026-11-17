"""
=============================================================================
Script:       Batch Get Contacts (Givebutter API)
Author:       Gemini, then modified a lot by mblain
Description:  Gets random stuff from the givebutter API. This script
              gets various things and is really more like edit-and-run.
              Todo: Make it flexible in the command line rather than the source.
=============================================================================
"""

import argparse
import csv
import json
import sys
import time
import requests

BASE_URL = "https://api.givebutter.com/v1/contacts"


def get_transactions(headers):
    # All the JSONs.
    json_results = []
    data_results = []

    next_url = "https://api.givebutter.com/v1/transactions?per_page=99"
    page = 1
    while next_url:
        print(
            f"[INFO] Getting transactions pg {page}.",
            file=sys.stderr,
        )
        #response = api_requests.get(next_url)
        response = requests.get(next_url, headers=headers)

        if response.status_code not in (200, 201):
            raise Exception(
                f"[ERROR] Failed | Status: {response.status_code} | {response.text}"
            )

        response_json = response.json()
        data = response_json["data"]

        json_results.append(response_json)
        data_results.append(data)

        # Pagination: Run request until links.next is null.
        next_url = response_json["links"]["next"]
        page += 1
    
    print(json.dumps(json_results, indent=2))
    
    

    

def get_contact(contact_id, headers):
    url = f"{BASE_URL}/{contact_id}"
    url = f"https://api.givebutter.com/v1/messages"
    
    url = f"https://api.givebutter.com/v1/contacts/{contact_id}" #/activities"
    #url = f"https://api.givebutter.com/v1/campaigns/" # {contact_id}" #/activities"
    #url = f"https://api.givebutter.com/v1/campaigns/{contact_id}" #/activities"
    #url = f"https://api.givebutter.com/v1/campaigns/{contact_id}/members?page=4" #/activities"
    #url = "https://givebutter.com/api/accounts/433829/search/get_transactions"
    #body = "{\"page\":1,\"per_page\":20,\"query\":\"\",\"sortByDesc\":\"transacted_at\",\"scope\":\"all\",\"include\":\"fund,team,member,dedication,paymentMethod,externalIds,discountCode,softCredits.contact,giving_space,customFieldResponses,appeal,plan\"}"
    url = f"https://api.givebutter.com/v1/transactions/{contact_id}"
    
    
    try:
        print(f"Calling {url}.", file=sys.stderr)
        response = requests.get(url, headers=headers)
        #response = requests.post(url, headers=headers, data=body)

        if response.status_code in (200, 201):
            print(f"[SUCCESS] Read {contact_id}", file=sys.stderr)
            print(response.text)
            return True
        else:
            print(
                f"[ERROR] Failed contact ID {contact_id} | Status: {response.status_code} | {response.text}", file=sys.stderr
            )
            return False

    except requests.exceptions.RequestException as e:
        print(f"[EXCEPT] Connection error for contact ID {contact_id}: {e}")
        return False

def main():
    parser = argparse.ArgumentParser(
        description="Read contact by id."
    )
    parser.add_argument(
        "-k", "--api-key", required=True, help="Givebutter API Secret Key"
    )
    parser.add_argument(
        "-i",
        "--id",
        required=True,
        dest="id",
        help="ID of contact to read",
    )

    args = parser.parse_args()
    
    headers = {
        "Authorization": f"Bearer {args.api_key}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }

    if args.id == 'transactions':
        get_transactions(headers)
    else:
        get_contact(args.id, headers)
    

if __name__ == "__main__":
    main()
