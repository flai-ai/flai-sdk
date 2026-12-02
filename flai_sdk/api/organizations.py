from .base import FlaiService


class FlaiOrganization(FlaiService):

    @staticmethod
    def _get_service_url(base_url: str, active_org_id: str = None) -> str:
        return f'{base_url}/organizations'

    def _get_me(self):
        return self.client.get(f'{"/".join(self.service_url.split("/")[:-1])}/oauth/me')

    def get_active_organization(self):
        return self._get_me()['active_organization_id']

    def get_organization_name_and_address(self):
        data = self._get_me()
        return f'"{data["organization"]["name"]}, {data["organization"]["address"]}"'

    def is_super_admin(self):
        return 'super-admin' in self._get_me()['user_permissions']

    def get_organizations(self):
        return self.client.get(self.service_url)

    def get_users(self, organization_id: str = None) -> list:
        """The organization's people, by first name: ``id``, ``first_name``, ``last_name``, ``email``
        and ``status`` (``active``, ``pending`` awaiting an administrator's approval, or
        ``suspended``). Guests are not listed.

        The ids are what ``FlaiMeasurementSets`` assigns work to. Needs a token with the
        ``read-users`` ability; a token made before Flai added that ability does not have it, so
        make a new one.

        :param organization_id: defaults to the token's active organization. It must be an
            organization the token may act in; any other answers 403.
        """
        organization_id = organization_id or self.active_org_id
        return self.client.get(f'{"/".join(self.service_url.split("/")[:-1])}/organization/{organization_id}/users')
