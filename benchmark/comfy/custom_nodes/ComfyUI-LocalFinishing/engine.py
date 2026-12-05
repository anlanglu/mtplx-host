"""Local, opt-in RGB finishing. Models are loaded only by enabled stages."""
import json
import math
import numpy as np
import torch
import torch.nn.functional as F
from PIL import Image
import kornia
import nodes
import comfy.model_management as mm
import comfy.utils
from comfy_extras.nodes_mask import GrowMask,ImageCompositeMasked
from comfy_extras.nodes_post_processing import Blur,Sharpen,ColorTransfer
from comfy_extras.nodes_upscale_model import UpscaleModelLoader
from comfy_extras.nodes_mediapipe import LoadMediaPipeFaceLandmarker,MediaPipeFaceLandmarker,MediaPipeFaceMask
from comfy_extras.nodes_flux import FluxGuidance

STAGES=('skin','face','hands','feet','upscale','color','sharpen')

def resize(image,width,height,method='lanczos'):
    return comfy.utils.common_upscale(image.movedim(-1,1),int(width),int(height),method,'disabled').movedim(1,-1)

def soft_mask(mask,expand=0,blur=0):
    mask=GrowMask.execute(mask.cpu(),int(expand),True).result[0]
    if blur:
        mask=Blur.execute(mask.unsqueeze(-1).expand(-1,-1,-1,3),int(blur),max(0.1,float(blur)/2)).result[0][:,:,:,0]
    return mask.clamp(0,1)

def blend(original,candidate,mask,strength=1.0):
    return ImageCompositeMasked.execute(original,candidate.to(original.device),0,0,False,mask*float(strength)).result[0]

def warp(image,matrix,width,height):
    # matrix maps output pixel coordinates to source pixel coordinates.
    ys,xs=torch.meshgrid(torch.arange(height,dtype=torch.float32),torch.arange(width,dtype=torch.float32),indexing='ij')
    xy=torch.stack([xs,ys,torch.ones_like(xs)],dim=-1)@torch.tensor(matrix,dtype=torch.float32).T
    grid=torch.stack((2*xy[:,:,0]/max(1,image.shape[2]-1)-1,2*xy[:,:,1]/max(1,image.shape[1]-1)-1),-1).unsqueeze(0).to(image.device)
    return F.grid_sample(image.movedim(-1,1),grid,mode='bilinear',padding_mode='border',align_corners=True).movedim(1,-1)

def similarity(source,target):
    source=np.asarray(source,dtype=np.float64);target=np.asarray(target,dtype=np.float64)
    sm,tm=source.mean(0),target.mean(0);s,t=source-sm,target-tm
    u,values,vt=np.linalg.svd((t.T@s)/len(s));d=np.eye(2)
    if np.linalg.det(u@vt)<0:d[1,1]=-1
    rotation=u@d@vt;scale=(values*np.diag(d)).sum()/(s*s).sum()*len(s)
    result=np.eye(3);result[:2,:2]=scale*rotation;result[:2,2]=tm-scale*rotation@sm
    return result

class FinishEngine:
    def __init__(self,options,save=None):
        self.options=options;self.save=save;self.models={};self.report={'stages':[],'warnings':[]};self.landmarks=None;self.landmark_key=None

    def save_stage(self,name,image):
        if name in STAGES and self.alpha is not None and image.shape[-1]==3:
            alpha=resize(self.alpha.expand(-1,-1,-1,3),image.shape[2],image.shape[1],'bilinear')[:,:,:,:1]
            image=torch.cat([image,alpha],-1)
        if self.save:self.save(name,image)

    def faces(self,image,config):
        key=(tuple(image.shape[:3]),config.get('detector_model','mediapipe_face_fp32.safetensors'),config.get('detector_variant','both'),config.get('max_faces',8),config.get('threshold',0.5))
        if self.landmarks is None or self.landmark_key!=key:
            model=LoadMediaPipeFaceLandmarker.execute(config.get('detector_model','mediapipe_face_fp32.safetensors')).result[0]
            self.landmarks=MediaPipeFaceLandmarker.execute(model,image,config.get('detector_variant','both'),int(config.get('max_faces',8)),float(config.get('threshold',0.5)),'previous' if len(image)>1 else 'empty').result[0]
            self.landmark_key=key
        return self.landmarks

    def select_faces(self,landmarks,config):
        selected=[];index=int(config.get('face_index',-1));minimum=int(config.get('min_face_size',16))
        for frame in landmarks['frames']:
            faces=[f for f in frame if min(f['bbox_xyxy'][2]-f['bbox_xyxy'][0],f['bbox_xyxy'][3]-f['bbox_xyxy'][1])>=minimum]
            faces.sort(key=lambda f:(f['bbox_xyxy'][2]-f['bbox_xyxy'][0])*(f['bbox_xyxy'][3]-f['bbox_xyxy'][1]),reverse=True)
            if index>=0:faces=faces[index:index+1]
            selected.append(faces)
        return dict(landmarks,frames=selected)

    def face_mask(self,landmarks,regions='all'):
        settings={'regions':regions} if isinstance(regions,str) else dict(regions,regions='custom')
        return MediaPipeFaceMask.execute(landmarks,settings).result[0]

    def skin(self,image,config):
        marks=self.select_faces(self.faces(image,config),config)
        count=sum(len(f) for f in marks['frames'])
        if not count:return image,{'faces':0,'skipped':'no face detected'}
        oval=self.face_mask(marks,{'face_oval':True,'lips':False,'left_eye':False,'right_eye':False,'irises':False})
        protected=self.face_mask(marks,{'face_oval':False,'lips':True,'left_eye':True,'right_eye':True,'irises':True})
        protected=soft_mask(protected,config.get('protect_margin',5),0)
        mask=soft_mask((oval-protected).clamp(0,1),-int(config.get('edge_inset',2)),int(config.get('feather',4)))
        result=[]
        for frame in image:
            x=frame.unsqueeze(0).movedim(-1,1).float().to(mm.get_torch_device())
            smoothed=kornia.filters.bilateral_blur(x,(int(config.get('radius',3))*2+1,)*2,float(config.get('sigma_color',0.05)),(float(config.get('sigma_space',3.0)),)*2,border_type='reflect')
            texture=float(config.get('texture_preservation',0.8))
            candidate=smoothed+(x-smoothed)*texture
            result.append(candidate.movedim(1,-1).to(image.device))
        return blend(image,torch.cat(result),mask,config.get('blend',0.35)),{'faces':count,'mask':mask,'method':'landmark-masked texture-preserving bilateral retouch'}

    def face(self,image,config):
        marks=self.select_faces(self.faces(image,config),config)
        count=sum(len(f) for f in marks['frames'])
        if not count:return image,{'faces':0,'skipped':'no face detected'}
        restore=UpscaleModelLoader.execute(config.get('model','GFPGANv1.4.pth')).result[0]
        if str(restore.architecture.id)!='GFPGAN':raise ValueError('Face restoration currently requires a GFPGAN-compatible model; use anatomy refinement for diffusion edits.')
        mm.load_models_gpu([restore.patcher],force_full_load=True)
        target=np.array([[192.98138,239.94708],[318.90277,240.1936],[256.63416,314.01935],[201.26117,371.41043],[313.08905,371.15118]])
        output=image.clone()
        for fi,faces in enumerate(marks['frames']):
            for f in faces:
                lm=np.asarray(f['landmarks_xy'])
                eyes=sorted([lm[[33,133]].mean(0),lm[[362,263]].mean(0)],key=lambda p:p[0])
                mouth=sorted([lm[61],lm[291]],key=lambda p:p[0])
                transform=similarity([eyes[0],eyes[1],lm[1],mouth[0],mouth[1]],target)
                aligned=warp(image[fi:fi+1],np.linalg.inv(transform),512,512)
                device=restore.patcher.load_device
                x=aligned.movedim(-1,1).float().to(device)*2-1
                restored=restore.model(x,randomize_noise=False)[0].clamp(-1,1).add(1).mul(0.5).movedim(1,-1).to(image.device)
                full=warp(restored,transform,image.shape[2],image.shape[1])
                one=dict(marks,frames=[[f]],image_size=(image.shape[1],image.shape[2]))
                mask=soft_mask(self.face_mask(one),-int(config.get('edge_inset',0)),int(config.get('feather',12)))
                output[fi:fi+1]=blend(output[fi:fi+1],full,mask,config.get('blend',0.35))
        return output,{'faces':count,'model':config.get('model','GFPGANv1.4.pth'),'blend':config.get('blend',0.35)}

    def diffusion_models(self,config):
        key=json.dumps({k:config.get(k) for k in ('model','encoder','clip_l','vae','loras','weight_dtype','gguf_runtime')},sort_keys=True)
        if key not in self.models:
            model_name=config.get('model','flux1-fill-dev.safetensors')
            encoder=config.get('encoder','t5xxl_fp16.safetensors');clip_l=config.get('clip_l','clip_l.safetensors')
            dynamic=config.get('gguf_runtime','dynamic')=='dynamic'
            if model_name.lower().endswith('.gguf'):
                cls='UnetLoaderGGUFDynamicVRAM' if dynamic else 'UnetLoaderGGUF'
                model=nodes.NODE_CLASS_MAPPINGS[cls]().load_unet(model_name)[0]
            else:model=nodes.UNETLoader().load_unet(model_name,config.get('weight_dtype','fp8_e4m3fn'))[0]
            if any(n.lower().endswith('.gguf') for n in (encoder,clip_l)):
                cls='DualCLIPLoaderGGUFDynamicVRAM' if dynamic else 'DualCLIPLoaderGGUF'
                clip=nodes.NODE_CLASS_MAPPINGS[cls]().load_clip(clip_l,encoder,'flux')[0]
            else:clip=nodes.DualCLIPLoader().load_clip(clip_l,encoder,'flux')[0]
            vae_name=config.get('vae','ae.safetensors')
            if vae_name.lower().endswith('.gguf'):raise ValueError('FLUX Fill refinement requires a native FLUX VAE')
            vae=nodes.VAELoader().load_vae(vae_name)[0]
            for lora in config.get('loras',[]):
                cls='GGUFLoraImport' if lora['name'].lower().endswith('.gguf') else 'LoraLoader'
                loader=nodes.NODE_CLASS_MAPPINGS[cls]()
                result=loader.load_lora(model=model,clip=clip,lora_name=lora['name'],strength_model=float(lora.get('strength_model',1)),strength_clip=float(lora.get('strength_clip',0)))
                model,clip=result[:2]
            self.models[key]=(model,clip,vae)
        return self.models[key]

    def refine_crop(self,image,mask,config,prompt,seed):
        model,clip,vae=self.diffusion_models(config)
        h,w=image.shape[1:3];guide=int(config.get('crop_resolution',512));scale=guide/max(h,w)
        width=max(32,round(w*scale/32)*32);height=max(32,round(h*scale/32)*32)
        pixels=resize(image,width,height)
        smallmask=resize(mask.unsqueeze(-1).expand(-1,-1,-1,3),width,height,'bilinear')[:,:,:,0]
        positive=nodes.CLIPTextEncode().encode(clip,prompt)[0]
        positive=FluxGuidance.execute(positive,float(config.get('guidance',30))).result[0]
        negative=nodes.ConditioningZeroOut().zero_out(positive)[0]
        positive,negative,latent=nodes.InpaintModelConditioning().encode(positive,negative,pixels,vae,smallmask,False)
        samples=nodes.KSampler().sample(model,int(seed),int(config.get('steps',20)),float(config.get('cfg',1)),config.get('sampler','euler'),config.get('scheduler','normal'),positive,negative,latent,float(config.get('denoise',0.65)))[0]
        decoded=nodes.VAEDecode().decode(vae,samples)[0]
        return resize(decoded,w,h)

    def anatomy(self,image,part,config):
        output=image.clone();total=0;allboxes=[]
        target=config.get('target','hand' if part=='hands' else 'foot')
        manual=config.get('boxes')
        prompts={'hands':'A natural anatomically plausible human hand, five distinct fingers, natural skin texture, consistent pose and lighting.','feet':'An anatomically plausible human foot, five natural toes, consistent pose, skin texture and lighting.'}
        for fi,frame in enumerate(image):
            detected_mask=None
            if manual is not None:boxes=manual
            else:
                detector=nodes.NODE_CLASS_MAPPINGS['LocalGroundedSAMMask']
                try:
                    detected_mask,report=detector.execute(frame.unsqueeze(0),target,float(config.get('threshold',0.25)),float(config.get('text_threshold',0.2)),-1,False).result
                    boxes=json.loads(report)[0]['boxes']
                except ValueError as e:
                    if 'No object matched' not in str(e):raise
                    boxes=[]
            index=int(config.get('object_index',-1))
            if index>=0:boxes=boxes[index:index+1]
            boxes=boxes[:int(config.get('max_regions',4))]
            allboxes.append(boxes)
            for bi,box in enumerate(boxes):
                x1,y1,x2,y2=map(float,box);padding=int(config.get('padding',32))
                l=max(0,int(x1)-padding);t=max(0,int(y1)-padding);r=min(image.shape[2],int(math.ceil(x2))+padding);b=min(image.shape[1],int(math.ceil(y2))+padding)
                if r<=l or b<=t:continue
                crop=output[fi:fi+1,t:b,l:r]
                mask=torch.zeros((1,b-t,r-l))
                ml=max(0,int(x1)-l);mt=max(0,int(y1)-t);mr=min(r-l,int(math.ceil(x2))-l);mb=min(b-t,int(math.ceil(y2))-t)
                mask[:,mt:mb,ml:mr]=1
                if detected_mask is not None:mask*=detected_mask[:,t:b,l:r].cpu()
                mask=soft_mask(mask,int(config.get('mask_expand',8)),int(config.get('feather',8)))
                self.save_stage(f'{part}_{fi}_{bi}_crop',crop)
                self.save_stage(f'{part}_{fi}_{bi}_mask',mask.unsqueeze(-1).expand(-1,-1,-1,3))
                seed=int(config.get('seed',0))+fi*100+bi
                candidate=self.refine_crop(crop,mask,config,config.get('prompt',prompts[part]),seed)
                output[fi:fi+1,t:b,l:r]=blend(crop,candidate,mask,config.get('blend',0.65));total+=1
        return output,{'regions_refined':total,'boxes':allboxes,'method':'local DINO/SAM detection + FLUX Fill crop/refine/stitch','experimental':True,**({'skipped':'no target detected'} if not total else {})}

    def upscale(self,image,config):
        original=image
        name=config.get('model','RealESRGAN_x4plus.pth')
        if name not in ('none','lanczos'):
            model=UpscaleModelLoader.execute(name).result[0]
            if str(model.purpose)=='FaceSR':raise ValueError('A face-restoration checkpoint cannot be used as a whole-image upscaler.')
            tile=int(config.get('tile',512));overlap=int(config.get('overlap',32))
            device=model.patcher.load_device
            mm.load_models_gpu([model.patcher],memory_required=tile*tile*3*4*max(model.scale,1)*384+image.nelement()*image.element_size(),force_full_load=True)
            frames=[]
            for frame in image:
                frames.append(comfy.utils.tiled_scale(frame.unsqueeze(0).movedim(-1,1).to(device),lambda a:model(a.float()),tile_x=tile,tile_y=tile,overlap=overlap,upscale_amount=model.scale,output_device=mm.intermediate_device()).movedim(1,-1))
            candidate=torch.cat(frames).clamp(0,1)
        else:candidate=image
        width=config.get('width');height=config.get('height');factor=float(config.get('scale',2.0))
        if width and not height:height=round(original.shape[1]*width/original.shape[2])
        elif height and not width:width=round(original.shape[2]*height/original.shape[1])
        elif not width:width=round(original.shape[2]*factor);height=round(original.shape[1]*factor)
        candidate=resize(candidate,int(width),int(height),config.get('resize_method','lanczos'))
        strength=float(config.get('blend',1.0))
        if strength<1:candidate=resize(original,int(width),int(height))*(1-strength)+candidate*strength
        return candidate,{'model':name,'width':int(width),'height':int(height),'tile':config.get('tile',512),'overlap':config.get('overlap',32)}

    def color(self,image,config,reference=None):
        x=image.float().movedim(-1,1);original=x
        exposure=float(config.get('exposure',0))
        if exposure:
            x=kornia.color.rgb_to_linear_rgb(x.clamp(0,1))*2**exposure
            x=kornia.color.linear_rgb_to_rgb(x.clamp(0,1))
        gains=x.new_tensor([1+float(config.get('temperature',0))*0.1,1+float(config.get('tint',0))*0.1,1-float(config.get('temperature',0))*0.1]).view(1,3,1,1)
        x=x*gains
        if config.get('auto_levels',False):
            stat=x[:1] if config.get('lock_stats',True) else x
            low=torch.quantile(stat.flatten(),float(config.get('black_percentile',0.5))/100)
            high=torch.quantile(stat.flatten(),float(config.get('white_percentile',99.5))/100)
            x=(x-low)/(high-low).clamp_min(1e-4)
        contrast=float(config.get('contrast',1));x=(x-0.5)*contrast+0.5
        x=kornia.enhance.adjust_saturation(x.clamp(0,1),float(config.get('saturation',1)))
        x=kornia.enhance.adjust_gamma(x.clamp(0,1),float(config.get('gamma',1)))
        strength=float(config.get('blend',1));result=(original*(1-strength)+x*strength).movedim(1,-1).clamp(0,1)
        if reference is not None and config.get('match_reference',False):
            result=ColorTransfer.execute(result,reference,config.get('match_method','reinhard_lab'),{'source_stats':'uniform'},float(config.get('match_strength',0.5))).result[0]
        return result,{'exposure':exposure,'contrast':contrast,'saturation':config.get('saturation',1),'gamma':config.get('gamma',1),'auto_levels':config.get('auto_levels',False)}

    def run(self,image,selection_mask=None,preservation_image=None,reference_image=None):
        if not self.options.get('enabled',False):return image,self.report
        alpha=image[:,:,:,3:] if image.shape[-1]>3 else None
        self.alpha=alpha
        current=image[:,:,:,:3];initial=current
        self.save_stage('base',image)
        order=self.options.get('order',list(STAGES))
        for stage in order:
            config=self.options.get(stage,{})
            if not config.get('enabled',False):continue
            if stage=='skin':current,info=self.skin(current,config)
            elif stage=='face':current,info=self.face(current,config)
            elif stage in ('hands','feet'):current,info=self.anatomy(current,stage,config)
            elif stage=='upscale':current,info=self.upscale(current,config)
            elif stage=='color':current,info=self.color(current,config,reference_image)
            elif stage=='sharpen':
                current=Sharpen.execute(current,int(config.get('radius',1)),float(config.get('sigma',1)),float(config.get('amount',0.2))).result[0];info={'amount':config.get('amount',0.2)}
            else:raise ValueError('Unknown finishing stage: '+stage)
            if info.get('skipped') and self.options.get('on_missing','skip')=='error':raise ValueError(stage+': '+info['skipped'])
            if 'mask' in info:
                self.save_stage(stage+'_mask',info.pop('mask').unsqueeze(-1).expand(-1,-1,-1,3))
            self.report['stages'].append({'name':stage,**info});self.save_stage(stage,current)
        if self.options.get('scope','image')=='region':
            if selection_mask is None or not torch.any(selection_mask>0):raise ValueError('Finishing scope=region requires a non-empty selection mask.')
            base=preservation_image[:,:,:,:3] if preservation_image is not None else initial
            base=comfy.utils.repeat_to_batch_size(base,current.shape[0]);base=resize(base,current.shape[2],current.shape[1])
            mask=resize(selection_mask.unsqueeze(-1).expand(-1,-1,-1,3),current.shape[2],current.shape[1],'bilinear')[:,:,:,0]
            current=blend(base,current,mask,self.options.get('blend',1.0))
            self.report['preservation']='Outside the resized selection uses the Lanczos-resized original/base image.'
        elif float(self.options.get('blend',1.0))!=1.0:
            original=resize(initial,current.shape[2],current.shape[1]);current=original*(1-float(self.options['blend']))+current*float(self.options['blend'])
        if alpha is not None:
            a=resize(alpha.expand(-1,-1,-1,3),current.shape[2],current.shape[1],'bilinear')[:,:,:,:1]
            current=torch.cat([current,a],-1)
        return current.clamp(0,1),self.report
