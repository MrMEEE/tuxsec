"""
Connection managers for different agent communication types.
"""
import asyncio
import json
import requests
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple, Any
from asgiref.sync import sync_to_async
from .models import Agent, AgentCommand


class BaseConnectionManager:
    """Base class for agent connection managers."""
    
    def __init__(self, agent: Agent):
        self.agent = agent
    
    async def test_connection(self) -> Dict[str, Any]:
        """Test connection to the agent."""
        raise NotImplementedError
    
    async def execute_command(self, command: str, parameters: Optional[Dict] = None) -> Dict[str, Any]:
        """Execute a firewalld command on the agent."""
        raise NotImplementedError
    
    async def get_firewall_status(self) -> Dict[str, Any]:
        """Get current firewall status from the agent."""
        raise NotImplementedError
    
    async def get_zones(self) -> List[Dict[str, Any]]:
        """Get firewall zones from the agent."""
        raise NotImplementedError
    
    async def get_rules(self) -> List[Dict[str, Any]]:
        """Get firewall rules from the agent."""
        raise NotImplementedError
    
    async def get_available_services(self) -> List[str]:
        """Get list of available firewalld services."""
        raise NotImplementedError


class AgentToServerManager(BaseConnectionManager):
    """Pull mode - Agent polls server for commands (agent_to_server connection type)."""
    
    async def test_connection(self) -> Dict[str, Any]:
        """Test if agent has connected recently."""
        if self.agent.last_seen:
            time_diff = datetime.now() - self.agent.last_seen.replace(tzinfo=None)
            if time_diff < timedelta(minutes=5):
                return {
                    'success': True,
                    'connection_type': 'Pull Mode (Agent to Server)',
                    'last_seen': self.agent.last_seen.isoformat(),
                    'message': 'Agent connected recently'
                }
        
        return {
            'success': False,
            'error': 'Agent has not connected recently or never connected'
        }
    
    async def execute_command(self, command: str, parameters: Optional[Dict] = None, module: str = 'firewalld') -> Dict[str, Any]:
        """Queue command for agent to execute on next poll."""
        try:
            # Create a pending command
            agent_command = AgentCommand.objects.create(
                agent=self.agent,
                module=module,
                action=command,
                params=parameters or {},
                status='pending'
            )
            
            return {
                'success': True,
                'message': 'Command queued for agent',
                'command_id': str(agent_command.id)
            }
        except Exception as e:
            return {
                'success': False,
                'error': str(e)
            }
    
    async def get_firewall_status(self) -> Dict[str, Any]:
        """Queue get_status command."""
        return await self.execute_command('get_status', module='firewalld')
    
    async def get_zones(self) -> List[Dict[str, Any]]:
        """Queue list_zones command."""
        result = await self.execute_command('list_zones', module='firewalld')
        # Note: This queues the command, actual results come later
        return []
    
    async def get_rules(self) -> List[Dict[str, Any]]:
        """Queue command to get rules."""
        # Note: This queues commands, actual results come later
        return []
    
    async def get_available_services(self) -> List[str]:
        """Queue command to get services."""
        result = await self.execute_command('list_services', module='firewalld')
        return []


class ServerToAgentManager(BaseConnectionManager):
    """Push mode - Server connects to agent (server_to_agent connection type)."""
    
    def __init__(self, agent: Agent):
        super().__init__(agent)
        self.base_url = f"https://{agent.ip_address}:{agent.agent_port}"
        self.headers = {}
        
        if agent.agent_api_key:
            self.headers['X-API-Key'] = agent.agent_api_key
    
    def _tls_verify(self):
        """Path to the CA cert to verify agents against, or True to use the
        default system trust store if the CA hasn't been provisioned yet.

        Deliberately never returns False: agent certs are issued by our own
        CA (not a public CA), so without the CA file present, verification
        against the system store will simply (and correctly) fail closed
        rather than silently skipping verification.
        """
        from django.conf import settings
        import os
        ca_path = getattr(settings, 'AGENT_CA_CERT_PATH', None)
        if ca_path and os.path.exists(ca_path):
            return ca_path
        return True
    
    async def test_connection(self) -> Dict[str, Any]:
        """Test HTTPS connection to agent."""
        try:
            response = requests.get(
                f"{self.base_url}/health", 
                headers=self.headers,
                verify=self._tls_verify(),
                timeout=10
            )
            
            if response.status_code == 200:
                data = response.json()
                return {
                    'success': True,
                    'connection_type': 'Push Mode (Server to Agent)',
                    'agent_version': data.get('version', 'Unknown'),
                    'modules': data.get('modules', []),
                    'message': 'Agent connection successful'
                }
            else:
                return {
                    'success': False,
                    'error': f'Agent returned status code: {response.status_code}'
                }
        except Exception as e:
            return {
                'success': False,
                'error': f'Agent connection failed: {str(e)}'
            }
    
    async def execute_command(self, command: str, parameters: Optional[Dict] = None, module: str = 'firewalld') -> Dict[str, Any]:
        """Execute command on agent via HTTPS POST."""
        try:
            payload = {
                'module': module,
                'action': command,
                'params': parameters or {}
            }
            
            response = requests.post(
                f"{self.base_url}/execute",
                json=payload,
                headers=self.headers,
                verify=self._tls_verify(),
                timeout=30
            )
            
            if response.status_code == 200:
                data = response.json()
                
                # Log the command
                AgentCommand.objects.create(
                    agent=self.agent,
                    module=module,
                    action=command,
                    params=parameters or {},
                    result=data.get('result', {}),
                    status='completed' if data.get('success') else 'failed'
                )
                
                return data
            else:
                return {
                    'success': False,
                    'error': f'HTTP request failed with status: {response.status_code}'
                }
        except Exception as e:
            return {
                'success': False,
                'error': str(e)
            }
    
    async def get_firewall_status(self) -> Dict[str, Any]:
        """Get firewall status from agent."""
        return await self.execute_command('get_status', module='firewalld')
    
    async def get_zones(self) -> List[Dict[str, Any]]:
        """Get firewall zones from agent."""
        result = await self.execute_command('list_zones', module='firewalld')
        if result.get('success'):
            zones = result.get('result', {}).get('zones', [])
            return zones if isinstance(zones, list) else []
        return []
    
    async def get_rules(self) -> List[Dict[str, Any]]:
        """Get firewall rules from agent."""
        zones_result = await self.get_zones()
        rules = []
        
        for zone in zones_result:
            zone_name = zone if isinstance(zone, str) else zone.get('name')
            if zone_name:
                zone_result = await self.execute_command('get_zone', {'zone': zone_name}, module='firewalld')
                if zone_result.get('success'):
                    zone_config = zone_result.get('result', {})
                    rules.append({
                        'zone': zone_name,
                        'config': zone_config
                    })
        
        return rules
    
    async def get_available_services(self) -> List[str]:
        """Get list of available firewalld services from agent."""
        result = await self.execute_command('list_services', module='firewalld')
        if result.get('success'):
            services = result.get('result', {}).get('services', [])
            return services if isinstance(services, list) else []
        return []


def get_connection_manager(agent: Agent) -> BaseConnectionManager:
    """Factory function to get the appropriate connection manager for an agent."""
    if agent.connection_type == 'server_to_agent':
        return ServerToAgentManager(agent)
    else:  # agent_to_server (pull mode)
        return AgentToServerManager(agent)