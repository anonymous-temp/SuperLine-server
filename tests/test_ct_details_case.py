"""EviMed lists NCT numbers in lower case; detail fetches must still match the registry's upper-case record."""
import asyncio

import httpx

from superline.integrations.trials_v2.sources import RegistryClient


def test_lowercase_nct_from_evimed_matches_registry_record():
    seen = []

    def handler(request):
        seen.append((request.url.path, request.url.params["filter.ids"]))
        return httpx.Response(200, json={"studies": [{
            "protocolSection": {
                "identificationModule": {"nctId": "NCT01234567", "briefTitle": "Prostatectomy exercise"},
                "statusModule": {"overallStatus": "RECRUITING"},
                "contactsLocationsModule": {"locations": [{"country": "China"}]},
            }
        }]})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = RegistryClient(http, None)
            async def no_wait():
                return None
            client.ct_slot = no_wait
            return await client.ct_details(["nct01234567"])

    rows, failures = asyncio.run(run())
    assert seen == [("/api/v2/studies", "NCT01234567")]
    assert [row["trial_id"] for row in rows] == ["NCT01234567"]
    assert not failures
