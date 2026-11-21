"""EviMed lists NCT numbers in lower case; detail fetches must still match the registry's upper-case record."""
import asyncio

import httpx

from superline.integrations.trials_v2.sources import RegistryClient


def test_lowercase_nct_from_evimed_matches_registry_record():
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(200, json={"protocolSection": {"identificationModule": {"nctId": "NCT01234567"}}})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = RegistryClient(http, None)
            async def no_wait():
                return None
            client.ct_slot = no_wait
            return await client.ct_details(["nct01234567"])

    asyncio.run(run())
    assert seen == ["/api/v2/studies/NCT01234567"]
