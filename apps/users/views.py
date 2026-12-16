"""
Autenticación personalizada

Sistema de autenticación con dos métodos:
1. Google OAuth (para admins)
2. Credenciales phone/password (para clientes)
"""
from rest_framework import serializers, status
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken
from django.contrib.auth import authenticate, get_user_model
from django.conf import settings
from apps.users.models import Role
import os
import base64
import json
import logging


logger = logging.getLogger(__name__)

User = get_user_model()


def _mask_client_id(value):
    if not value:
        return '<missing>'
    value = str(value)
    if len(value) <= 12:
        return value[:3] + '...'
    return f'{value[:8]}...{value[-12:]}'


def _get_unverified_token_debug(token):
    """Return non-sensitive JWT claims for troubleshooting without logging the token."""
    try:
        payload = token.split('.')[1]
        payload += '=' * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload.encode('ascii')))
        return {
            'aud': claims.get('aud'),
            'iss': claims.get('iss'),
            'exp': claims.get('exp'),
            'iat': claims.get('iat'),
            'email_verified': claims.get('email_verified'),
        }
    except Exception as exc:
        return {'decode_error': type(exc).__name__}


class LoginSerializer(serializers.Serializer):
    """Login con username (phone1) y password"""
    username = serializers.CharField()
    password = serializers.CharField(write_only=True)


class LoginView(APIView):
    """
    Login con credenciales (para clientes)
    
    POST /api/auth/login/
    {
        "username": "3123456789",  // phone1
        "password": "31234567891990"  // phone1 + birth_year
    }
    """
    permission_classes = []
    
    def post(self, request):
        serializer = LoginSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        
        username = serializer.validated_data['username']
        password = serializer.validated_data['password']
        
        user = authenticate(username=username, password=password)
        
        if user is None:
            return Response({
                'error': 'Invalid credentials. Please check your username and password.'
            }, status=status.HTTP_401_UNAUTHORIZED)
        
        # Verificar que sea cliente
        if not user.has_role(Role.CLIENTE):
            return Response({
                'error': 'This authentication method is only for clients. Please use Google login for administrators.'
            }, status=status.HTTP_403_FORBIDDEN)
        
        # Generar tokens JWT
        refresh = RefreshToken.for_user(user)
        
        return Response({
            'access': str(refresh.access_token),
            'refresh': str(refresh),
            'user': {
                'id': user.id,
                'email': user.email,
                'name': user.name,
                'roles': user.get_roles()
            }
        })


class GoogleLoginSerializer(serializers.Serializer):
    """Login con Google token"""
    id_token = serializers.CharField()


class GoogleLoginView(APIView):
    """
    Login con Google (para admins)
    
    POST /api/auth/google/
    {
        "id_token": "eyJhbGciOi..."  // Token de Google
    }
    
    Solo permite emails configurados en ADMIN_EMAILS del .env
    """
    permission_classes = []
    
    def post(self, request):
        from google.oauth2 import id_token
        from google.auth.transport import requests as google_requests
        
        serializer = GoogleLoginSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        
        token = serializer.validated_data['id_token']

        configured_client_id = settings.GOOGLE_OAUTH_CLIENT_ID
        logger.warning(
            '[GOOGLE_AUTH] received token: length=%s, parts=%s, configured_client_id=%s, claims=%s',
            len(token),
            len(token.split('.')),
            _mask_client_id(configured_client_id),
            _get_unverified_token_debug(token),
        )

        if not configured_client_id:
            logger.error('[GOOGLE_AUTH] GOOGLE_CLIENT_ID is missing in Django runtime')
            return Response({
                'error': 'Google OAuth is not configured on the server'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        
        try:
            # Verificar el token con Google
            idinfo = id_token.verify_oauth2_token(
                token, 
                google_requests.Request(), 
                configured_client_id,
                # Tolerar pequeñas diferencias entre el reloj del servidor y Google.
                clock_skew_in_seconds=10,
            )

            logger.warning(
                '[GOOGLE_AUTH] token verified: issuer=%s, audience=%s, email_verified=%s',
                idinfo.get('iss'),
                idinfo.get('aud'),
                idinfo.get('email_verified'),
            )
            
            # Extraer información
            email = idinfo['email']
            google_id = idinfo['sub']
            name = idinfo.get('name', '')
            picture = idinfo.get('picture', '')
            
            # Verificar que el email esté en la lista de admins permitidos
            allowed_admin_emails = os.getenv('ADMIN_EMAILS', '').split(',')
            allowed_admin_emails = [e.strip() for e in allowed_admin_emails if e.strip()]
            
            if email not in allowed_admin_emails:
                logger.warning(
                    '[GOOGLE_AUTH] email not authorized: email_domain=%s, configured_admin_count=%s',
                    email.split('@')[-1] if '@' in email else '<invalid>',
                    len(allowed_admin_emails),
                )
                return Response({
                    'error': 'Email not authorized as administrator'
                }, status=status.HTTP_403_FORBIDDEN)
            
            # Buscar o crear el usuario
            user, created = User.objects.get_or_create(
                email=email,
                defaults={
                    'username': email,
                    'name': name,
                    'google_id': google_id,
                    'profile_picture': picture
                }
            )
            
            # Actualizar datos si ya existía
            if not created:
                user.name = name
                user.google_id = google_id
                user.profile_picture = picture
                user.save()
            
            # Asignar rol admin si no lo tiene
            admin_role, _ = Role.objects.get_or_create(name=Role.ADMIN)
            if not user.has_role(Role.ADMIN):
                from apps.users.models import UserRole
                UserRole.objects.create(user=user, role=admin_role)
            
            # Generar tokens JWT
            refresh = RefreshToken.for_user(user)
            
            return Response({
                'access': str(refresh.access_token),
                'refresh': str(refresh),
                'user': {
                    'id': user.id,
                    'email': user.email,
                    'name': user.name,
                    'picture': user.profile_picture,
                    'roles': user.get_roles()
                }
            })
            
        except ValueError as e:
            logger.exception(
                '[GOOGLE_AUTH] token verification failed: error=%s, configured_client_id=%s, claims=%s',
                str(e),
                _mask_client_id(configured_client_id),
                _get_unverified_token_debug(token),
            )
            return Response({
                'error': 'Token de Google inválido'
            }, status=status.HTTP_401_UNAUTHORIZED)


class LogoutView(APIView):
    """
    Logout (blacklist del refresh token)
    
    POST /api/auth/logout/
    {
        "refresh": "eyJhbGciOi..."
    }
    """
    def post(self, request):
        try:
            refresh_token = request.data.get('refresh')
            token = RefreshToken(refresh_token)
            token.blacklist()
            return Response({'message': 'Logout exitoso'})
        except Exception:
            return Response({'error': 'Token inválido'}, status=status.HTTP_400_BAD_REQUEST)
