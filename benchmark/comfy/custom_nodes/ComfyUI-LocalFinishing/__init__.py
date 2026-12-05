import json
from pathlib import Path
import numpy as np
import torch
from PIL import Image,ImageColor
import nodes
import folder_paths
from comfy_api.latest import ComfyExtension,io
from comfy_extras.nodes_video import GetVideoComponents,CreateVideo
from comfy_extras.nodes_frame_interpolation import FrameInterpolationModelLoader,FrameInterpolate
from comfy_extras.nodes_images import ImageColorSpace
from .engine import FinishEngine,STAGES

MISSING=object()

class LocalLoadImageRGBA(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(node_id='LocalLoadImageRGBA',display_name='Load Saved Image - Preserve Alpha',category='image/finishing/local',inputs=[io.Combo.Input('image',options=nodes.LoadImage.INPUT_TYPES()['required']['image'][0])],outputs=[io.Image.Output()])
    @classmethod
    def fingerprint_inputs(cls,image):return nodes.LoadImage.IS_CHANGED(image)
    @classmethod
    def execute(cls,image):
        rgb,mask=nodes.LoadImage().load_image(image)
        # Native LoadImage decodes eight-bit alpha and returns its inverse as MASK.
        # Round after inversion to prevent one-level loss in native PNG truncation.
        alpha=(1-mask).mul(255).round().div(255).unsqueeze(-1)
        if alpha.shape[1:3]!=rgb.shape[1:3]:alpha=torch.ones_like(rgb[:,:,:,:1])
        return io.NodeOutput(torch.cat([rgb,alpha],-1))

class OptionalImageFinishing(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(node_id='OptionalImageFinishing',display_name='Optional Local Finishing - OFF by Default',category='image/finishing/local',inputs=[
            io.Image.Input('image'),io.Boolean.Input('enabled',default=False),
            io.String.Input('options',default='{"skin":{"enabled":false},"face":{"enabled":false},"hands":{"enabled":false},"feet":{"enabled":false},"upscale":{"enabled":false},"color":{"enabled":false},"sharpen":{"enabled":false}}',multiline=True),
            io.String.Input('filename_prefix',default='Finishing/result'),
            io.Mask.Input('selection_mask',optional=True,lazy=True),
            io.Image.Input('preservation_image',optional=True,lazy=True),
            io.Image.Input('reference_image',optional=True,lazy=True),
        ],outputs=[io.Image.Output(),io.String.Output(display_name='finishing_report')])

    @classmethod
    def check_lazy_status(cls,enabled,options,selection_mask=MISSING,preservation_image=MISSING,reference_image=MISSING,**kwargs):
        if not enabled:return []
        opts=json.loads(options);wanted=[]
        if opts.get('scope','image')=='region':
            if selection_mask is None:wanted.append('selection_mask')
            if preservation_image is None:wanted.append('preservation_image')
        if opts.get('color',{}).get('match_reference') and reference_image is None:wanted.append('reference_image')
        return wanted

    @classmethod
    def execute(cls,image,enabled,options,filename_prefix,selection_mask=MISSING,preservation_image=MISSING,reference_image=MISSING):
        if not enabled:return io.NodeOutput(image,'{"enabled":false}')
        opts=json.loads(options);opts['enabled']=True;files=[]
        def save(name,data):
            if not opts.get('save_stages',True):return
            saved=nodes.SaveImage().save_images(data,filename_prefix+'_stage_'+name)
            files.extend(dict(item,role=name) for item in saved['ui']['images'])
        engine=FinishEngine(opts,save)
        result,report=engine.run(image,None if selection_mask is MISSING else selection_mask,None if preservation_image is MISSING else preservation_image,None if reference_image is MISSING else reference_image)
        text=json.dumps(report)
        return io.NodeOutput(result,text,ui={'images':files,'finishing_report':[text]})

class OptionalVideoFinishing(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(node_id='OptionalVideoFinishing',display_name='Optional Local Video Finishing - OFF by Default',category='video/finishing/local',inputs=[io.Video.Input('video'),io.Boolean.Input('enabled',default=False),io.String.Input('options',default='{}',multiline=True),io.String.Input('filename_prefix',default='Finishing/video')],outputs=[io.Video.Output(),io.String.Output(display_name='finishing_report')])

    @classmethod
    def execute(cls,video,enabled,options,filename_prefix):
        if not enabled:return io.NodeOutput(video,'{"enabled":false}')
        opts=json.loads(options);opts['enabled']=True
        # Native component extraction/reassembly preserves the original soundtrack and FPS.
        frames,audio,fps,bit_depth,color_space=GetVideoComponents.execute(video).result
        opts['save_stages']=False
        if color_space!='sRGB':frames=ImageColorSpace.execute(frames,color_space,'sRGB').result[0]
        result,report=FinishEngine(opts).run(frames)
        interpolation=opts.get('interpolate',{})
        if interpolation.get('enabled',False):
            if len(result)<2:raise ValueError('Frame interpolation requires at least two frames.')
            model=FrameInterpolationModelLoader.execute(interpolation.get('model','rife_v4.26.safetensors')).result[0]
            multiplier=int(interpolation.get('multiplier',2));count=len(result)
            result=FrameInterpolate.execute(model,result,multiplier).result[0]
            # Keep the original duration and audio endpoint by holding the final frame.
            if len(result)<count*multiplier:
                result=__import__('torch').cat([result,result[-1:].repeat(count*multiplier-len(result),1,1,1)])
            fps*=multiplier
            report['interpolation']={'model':interpolation.get('model','rife_v4.26.safetensors'),'multiplier':multiplier,'duration_preserved':True}
        requested=opts.get('color_space',color_space)
        if requested!='sRGB':result=ImageColorSpace.execute(result,'sRGB',requested).result[0]
        color_space=requested
        bit_depth=opts.get('bit_depth',bit_depth)
        if opts.get('hands',{}).get('enabled') or opts.get('feet',{}).get('enabled'):
            report['warnings'].append('Anatomy refinement is framewise and experimental; temporal stability is not guaranteed.')
        output=CreateVideo.execute(result,fps,audio,bit_depth,color_space).result[0]
        report.update(fps=fps,frames=len(result),audio_preserved=audio is not None,color_space=color_space,bit_depth=bit_depth)
        return io.NodeOutput(output,json.dumps(report),ui={'finishing_report':[json.dumps(report)]})

class LocalImageSave(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(node_id='LocalImageSave',display_name='Save JPEG / WebP - Local',category='image/finishing/local',is_output_node=True,inputs=[io.Image.Input('images'),io.String.Input('filename_prefix',default='Finishing/export'),io.Combo.Input('format',options=['jpeg','webp'],default='webp'),io.Int.Input('quality',default=95,min=1,max=100),io.Boolean.Input('lossless',default=False),io.String.Input('matte',default='#FFFFFF')],outputs=[io.Image.Output()])

    @classmethod
    def execute(cls,images,filename_prefix,format,quality,lossless,matte='#FFFFFF'):
        if format not in ('jpeg','webp'):raise ValueError('Only JPEG and WebP are supported here; use SaveImageAdvanced for PNG/EXR/AVIF.')
        folder,name,counter,subfolder,_=folder_paths.get_save_image_path(filename_prefix,folder_paths.get_output_directory(),images[0].shape[1],images[0].shape[0])
        files=[]
        for image in images:
            array=np.clip(np.rint(image.cpu().numpy()*255),0,255).astype(np.uint8)
            pil=Image.fromarray(array)
            if format=='jpeg':
                background=Image.new('RGB',pil.size,ImageColor.getrgb(matte))
                background.paste(pil,mask=pil.getchannel('A') if pil.mode=='RGBA' else None);pil=background
            filename=f'{name}_{counter:05}_.{"jpg" if format=="jpeg" else "webp"}'
            kwargs={'quality':quality}
            if format=='webp':kwargs.update(lossless=lossless,method=6)
            pil.save(str(Path(folder)/filename),**kwargs);files.append({'filename':filename,'subfolder':subfolder,'type':'output','role':'final'});counter+=1
        return io.NodeOutput(images,ui={'images':files})

class StageNode(io.ComfyNode):
    stage='color'
    title='Local Finishing Stage'
    @classmethod
    def define_schema(cls):
        return io.Schema(node_id=cls.__name__,display_name=cls.title,category='image/finishing/local',inputs=[io.Image.Input('image'),io.Boolean.Input('enabled',default=False),io.String.Input('options',default='{}',multiline=True)],outputs=[io.Image.Output(),io.String.Output(display_name='report')])
    @classmethod
    def execute(cls,image,enabled,options):
        if not enabled:return io.NodeOutput(image,'{"enabled":false}')
        config=json.loads(options);config['enabled']=True
        result,report=FinishEngine({'enabled':True,cls.stage:config,'save_stages':False}).run(image)
        return io.NodeOutput(result,json.dumps(report))

class LocalFaceRestore(StageNode):stage='face';title='Local Face Restoration - GFPGAN + Landmarks'
class LocalSkinRetouch(StageNode):stage='skin';title='Local Skin Retouch - Texture-Preserving Face Mask'
class LocalHandDetailer(StageNode):stage='hands';title='Local Hand Detailer - DINO / SAM / FLUX Crop Repair'
class LocalFeetDetailer(StageNode):stage='feet';title='Local Feet Detailer - DINO / SAM / FLUX Crop Repair'
class LocalColorCorrection(StageNode):stage='color';title='Local Color Correction'

class FinishingExtension(ComfyExtension):
    async def get_node_list(self):return [OptionalImageFinishing,OptionalVideoFinishing,LocalImageSave,LocalFaceRestore,LocalSkinRetouch,LocalHandDetailer,LocalFeetDetailer,LocalColorCorrection,LocalLoadImageRGBA]
async def comfy_entrypoint():return FinishingExtension()
