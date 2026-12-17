API Docs
========

TROVE provides a few useful API endpoints:

1. Get the scores for all candidates from a nonlocalized event name (e.g., S251112cm)
2. Get the scores for all candidates in a cone search from a nonlocalized event name. This can be useful for, e.g., prioritizing candidates for followup with a telescope.
3. Uploading new targets and/or new photometry.
4. Getting information about a specific target: its candidate host galaxies, associated AGN, photometry,
   light curve metrics, point source score, and minor planet match.
5. Getting and posting comments on a target.
6. Cone searches and Pcc host galaxy searches of TROVE's galaxy, AGN, and star catalogs.

API Quickstart
--------------
Details and examples with curl commands to access the endpoints are on the RESTful API Reference docs
page: https://trove.as.arizona.edu/api/docs

An example curl command is:

.. code-block:: bash
		
   curl -X 'GET' \
       'https://trove.as.arizona.edu/api/score/S251112cm' \
       -H 'Authorization: Bearer <api_token>'

where you replace <api_token> with the API token listed on your user profile page,
https://trove.as.arizona.edu/users/profile/. If your token is ever exposed, you can
click the "edit" button in the top right corner, then scroll down and click
"Regenerate API Token" on that page; the old token stops working immediately and it will display a new token.
If you are doing this in python, see the example Jupyter notebooks for `basic usage <nbs/basic_usage.html>`_
and the `target endpoints <nbs/target_endpoints.html>`_.

.. toctree::
   :maxdepth: 2
   :hidden:

   Example Notebook <nbs/basic_usage>
   Target Endpoints Notebook <nbs/target_endpoints>
   API Reference <https://trove.as.arizona.edu/api/docs>
