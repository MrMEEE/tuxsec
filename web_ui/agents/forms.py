from django import forms
from .models import Agent


class AgentForm(forms.ModelForm):
    """Form for creating and editing agents"""
    
    class Meta:
        model = Agent
        fields = [
            'hostname', 'ip_address', 'connection_type', 'port',
            'agent_port', 'agent_api_key', 'sync_interval_seconds', 'description'
        ]
        widgets = {
            'hostname': forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': 'Enter hostname'
            }),
            'ip_address': forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': '192.168.1.100'
            }),
            'connection_type': forms.Select(attrs={
                'class': 'form-select',
                'id': 'connection_type'
            }),
            'port': forms.NumberInput(attrs={
                'class': 'form-control',
                'placeholder': '8443'
            }),
            'agent_port': forms.NumberInput(attrs={
                'class': 'form-control',
                'placeholder': '8444'
            }),
            'agent_api_key': forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': 'API key for agent authentication'
            }),
            'sync_interval_seconds': forms.NumberInput(attrs={
                'class': 'form-control',
                'placeholder': '60',
                'min': '0',
            }),
            'description': forms.Textarea(attrs={
                'class': 'form-control',
                'rows': 3,
                'placeholder': 'Optional description of this agent'
            }),
        }
        help_texts = {
            'sync_interval_seconds': 'Auto-sync interval in seconds (0 to disable)',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        
        # Set default ports based on connection type
        if not self.instance.pk:  # New instance
            self.initial['port'] = 8443
            self.initial['agent_port'] = 8444
            self.initial['sync_interval_seconds'] = 60  # Default 60 seconds

    def clean(self):
        cleaned_data = super().clean()
        connection_type = cleaned_data.get('connection_type')
        agent_api_key = cleaned_data.get('agent_api_key')

        # Validation for server-to-agent connections
        if connection_type == 'server_to_agent':
            if not agent_api_key:
                raise forms.ValidationError(
                    "API key is required for server-to-agent connections."
                )

        return cleaned_data
